"""App de control de acceso biometrico facial.

Uso:
  python -m src.app               # menu interactivo
  python -m src.app --register X  # registro directo
  python -m src.app --verify      # verificacion directa
"""
import argparse
import csv
import json
import os
import re
import sqlite3
import sys
import threading
import uuid
from datetime import datetime

import cv2
import numpy as np

# --- Configuracion ---
SETTINGS_PATH = os.path.join("config", "settings.json")
DB_PATH = "data.db"
SCORES_CSV = "scores.csv"
DATASET_DIR = "dataset_rostros"
CASCADE_PATH = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
MODEL_NAME = "Facenet512"
UMBRAL = 0.40
N_FOTOS = 10


def load_settings():
    """Carga settings.json; devuelve defaults si falta o falla."""
    settings = {
        "sync_enabled": False,
        "firebase_credentials_path": "config/serviceAccountKey.json",
    }
    if os.path.exists(SETTINGS_PATH):
        try:
            with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                settings.update(json.load(f))
        except Exception as e:
            print(f"[WARN] No se pudo leer settings.json: {e}")
    return settings


def init_db():
    """Crea tabla events si no existe y devuelve la conexion."""
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events("
        "id TEXT PRIMARY KEY, ts TEXT, user TEXT, tipo TEXT, "
        "veredicto TEXT, score REAL, synced INTEGER DEFAULT 0)"
    )
    # Migracion: agregar 'synced' a DBs creadas antes de este parche
    cols = [row[1] for row in conn.execute("PRAGMA table_info(events)").fetchall()]
    if "synced" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN synced INTEGER DEFAULT 0")
        # Filas preexistentes: asumimos que el codigo viejo ya las pusheo
        # sincronicamente. Marcarlas synced=1 evita re-pushear todo al arrancar.
        conn.execute("UPDATE events SET synced=1")
        print("[OK] Migracion: columna 'synced' agregada; filas viejas marcadas synced=1.")
    conn.commit()
    return conn


# --- Firestore (lazy, tolerante a fallos) ---
_firestore_client = None
_firestore_failed = False


def get_firestore(settings):
    """Inicializa Firestore una sola vez; None si no aplica o falla."""
    global _firestore_client, _firestore_failed
    if _firestore_failed or not settings.get("sync_enabled"):
        return None
    if _firestore_client is not None:
        return _firestore_client
    creds = settings.get("firebase_credentials_path", "")
    if not os.path.exists(creds):
        print(f"[WARN] sync_enabled=true pero falta {creds}. Sync deshabilitado.")
        _firestore_failed = True
        return None
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore
        try:
            firebase_admin.get_app()
        except ValueError:
            firebase_admin.initialize_app(credentials.Certificate(creds))
        _firestore_client = firestore.client()
        print("[OK] Firestore conectado.")
        return _firestore_client
    except Exception as e:
        print(f"[WARN] Firestore init fallo: {e}")
        _firestore_failed = True
        return None


def validate_sync_config(settings):
    """Valida que la config de sync sea consistente. No inicializa el SDK.

    Returns:
        (True, None) si sync esta deshabilitado o las credenciales son validas.
        (False, motivo) si sync esta habilitado pero la config esta rota.
    """
    if not settings.get("sync_enabled"):
        return True, None
    creds = settings.get("firebase_credentials_path", "")
    if not creds:
        return False, "firebase_credentials_path esta vacio en settings.json"
    if not os.path.exists(creds):
        return False, f"no existe el archivo {creds}"
    try:
        with open(creds, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        return False, f"{creds} no es JSON valido: {e}"
    except OSError as e:
        return False, f"no pude leer {creds}: {e}"
    required = {"type", "project_id", "private_key", "client_email"}
    missing = required - set(data.keys())
    if missing:
        faltantes = ", ".join(sorted(missing))
        return False, f"{creds} no parece un service account (faltan: {faltantes})"
    return True, None


def _print_sync_banner(reason):
    """Imprime un banner imposible de ignorar cuando sync esta roto."""
    border = "!" * 72
    print(border)
    print("!  SYNC A FIRESTORE HABILITADO PERO ROTO")
    print(border)
    for line in [
        f"Motivo: {reason}",
        "",
        "Consecuencia:",
        "  - Los eventos se guardan SOLO en SQLite local.",
        "  - Firestore estara VACIO.",
        "  - Si esto es una demo con el profesor, NO vera ningun evento.",
        "",
        "Arreglo:",
        "  1. Copia tu serviceAccountKey.json a config/",
        "  2. Verifica firebase_credentials_path en config/settings.json",
        "  3. Corre: python -m src.smoke_test",
        "  4. Volve a correr esta app",
    ]:
        print(f"! {line}")
    print(border)


# --- Sync worker (outbox pattern) ---
_sync_thread = None
_sync_stop = threading.Event()
_sync_wake = threading.Event()


def _sync_worker(settings):
    """Background: drena events.synced=0 hacia Firestore. Reintenta sin perder nada."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        while not _sync_stop.is_set():
            client = get_firestore(settings)
            if client is None:
                if _sync_stop.is_set():
                    break
                _sync_wake.wait(timeout=30)
                _sync_wake.clear()
                continue

            try:
                rows = conn.execute(
                    "SELECT id, ts, user, tipo, veredicto, score FROM events "
                    "WHERE synced=0 ORDER BY ts LIMIT 50"
                ).fetchall()
            except Exception as e:
                print(f"[WARN] sync worker SELECT fallo: {e}")
                _sync_stop.wait(5)
                continue

            if not rows:
                if _sync_stop.is_set():
                    break
                _sync_wake.wait(timeout=10)
                _sync_wake.clear()
                continue

            synced_ids = []
            for row in rows:
                if _sync_stop.is_set():
                    break
                event_id, ts, user, tipo, veredicto, score = row
                try:
                    client.collection("events").document(event_id).set({
                        "ts": ts,
                        "user": user,
                        "tipo": tipo,
                        "veredicto": veredicto,
                        "score": float(score) if score is not None else None,
                    })
                    synced_ids.append(event_id)
                except Exception as e:
                    print(f"[WARN] Firestore write fallo para {event_id}: {e}")
                    break  # reintentar el batch en el proximo ciclo

            if synced_ids:
                try:
                    placeholders = ",".join("?" * len(synced_ids))
                    conn.execute(
                        f"UPDATE events SET synced=1 WHERE id IN ({placeholders})",
                        synced_ids,
                    )
                    conn.commit()
                except Exception as e:
                    print(f"[WARN] sync worker UPDATE fallo: {e}")
    finally:
        conn.close()


def start_sync_worker(settings):
    """Arranca el thread de sync. Idempotente. No-op si sync deshabilitado."""
    global _sync_thread
    if not settings.get("sync_enabled"):
        print("[OK] Sync deshabilitado (sync_enabled=false). Solo SQLite local.")
        return
    ok, reason = validate_sync_config(settings)
    if not ok:
        _print_sync_banner(reason)
        return
    if _sync_thread is not None and _sync_thread.is_alive():
        return
    _sync_stop.clear()
    _sync_thread = threading.Thread(
        target=_sync_worker,
        args=(settings,),
        daemon=True,
        name="firestore-sync",
    )
    _sync_thread.start()
    print("[OK] Sync worker iniciado (outbox async).")


def stop_sync_worker(timeout=10):
    """Senaliza al worker y espera a que termine el batch actual."""
    global _sync_thread
    _sync_stop.set()
    _sync_wake.set()
    if _sync_thread is not None:
        _sync_thread.join(timeout=timeout)
        _sync_thread = None


_db_lock = threading.Lock()


def log_event(conn, settings, user, tipo, veredicto, score):
    """Escribe en SQLite (fuente de verdad). El worker replica a Firestore."""
    event_id = str(uuid.uuid4())
    ts = datetime.now().isoformat(timespec="seconds")
    try:
        with _db_lock:
            conn.execute(
                "INSERT INTO events(id, ts, user, tipo, veredicto, score, synced) "
                "VALUES (?, ?, ?, ?, ?, ?, 0)",
                (event_id, ts, user, tipo, veredicto, score),
            )
            conn.commit()
        print(f"[EVENT] {tipo} {veredicto} user={user} score={score}")
    except Exception as e:
        print(f"[WARN] SQLite insert fallo: {e}")
        return
    # Despertar el worker para que procese el nuevo evento ya mismo
    if _sync_thread is not None and _sync_thread.is_alive():
        _sync_wake.set()


# --- Vision ---
def build_embedding(frame):
    """Calcula embedding normalizado del primer rostro.

    enforce_detection=True: si no hay rostro detectable en el frame,
    retorna None. Evita la clase de falso-aceptado en la que un frame
    sin rostro produce un embedding determinista sobre el fondo que
    puntua por encima del umbral contra algun usuario real.
    """
    from deepface import DeepFace
    try:
        reps = DeepFace.represent(
            img_path=frame,
            model_name=MODEL_NAME,
            enforce_detection=True,
            detector_backend="opencv",
        )
    except ValueError:
        # DeepFace levanta ValueError cuando enforce_detection=True
        # y no encuentra ningun rostro en la imagen.
        return None
    if not reps:
        return None
    vec = np.asarray(reps[0]["embedding"], dtype=np.float32)
    n = np.linalg.norm(vec)
    return vec / n if n > 0 else vec

def detect_face_rect(gray, detector):
    """Devuelve el rectangulo del rostro mas grande o None."""
    faces = detector.detectMultiScale(gray, 1.1, 5)
    if len(faces) == 0:
        return None
    return max(faces, key=lambda f: f[2] * f[3])


# --- Registro ---
_SAFE_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")


def _validate_name(name):
    """Rechaza nombres que podrian escapar de DATASET_DIR."""
    if not isinstance(name, str) or not _SAFE_NAME.match(name):
        raise ValueError(
            f"Nombre invalido: {name!r}. Solo se permiten letras, "
            f"numeros, guion y guion bajo (1-32 chars)."
        )
    base = os.path.realpath(DATASET_DIR)
    target = os.path.realpath(os.path.join(base, name))
    try:
        common = os.path.commonpath([base, target])
    except ValueError:
        raise ValueError(f"Nombre escapa del directorio de datos: {name!r}")
    if common != base:
        raise ValueError(f"Nombre escapa del directorio de datos: {name!r}")
    return name

def draw_text_input(frame, prompt, text):
    """Dibuja una caja de texto en la ventana de OpenCV."""
    overlay = frame.copy()
    cv2.rectangle(overlay, (0, 0), (frame.shape[1], 80), (0, 0, 0), -1)
    cv2.addWeighted(overlay, 0.6, frame, 0.4, 0, frame)
    cv2.putText(frame, prompt + text + "_", (10, 35), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 255), 2)
    cv2.putText(frame, "[ENTER] confirmar  [ESC] cancelar", (10, 65), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
    return frame


def register_user(cap, detector, name, conn=None, settings=None):
    """Captura N fotos y guarda embeddings.npy para el usuario."""
    try:
        name = _validate_name(name)
    except ValueError as e:
        print(f"[ERROR] {e}")
        return

    out_dir = os.path.join(DATASET_DIR, name)
    os.makedirs(out_dir, exist_ok=True)
    collected = []
    print(f"[INFO] Registrando '{name}'. ESPACIO por foto, Q para abortar.")
    
    while len(collected) < N_FOTOS:
        ok, frame = cap.read()
        if not ok: break
        
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        rect = detect_face_rect(gray, detector)
        if rect is not None:
            x, y, w, h = rect
            cv2.rectangle(frame, (x, y), (x + w, y + h), (0, 255, 0), 2)
            
        cv2.putText(frame, f"REGISTRO: {name}  {len(collected)}/{N_FOTOS}", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 255), 2)
        cv2.putText(frame, "[ESPACIO] foto  [Q] abortar", (10, 60), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)
        cv2.imshow("Control de Acceso", frame)
        
        key = cv2.waitKey(1) & 0xFF
        if (key == ord('q') or key == ord('Q')):
            if conn is not None:
                log_event(conn, settings, name, "registro", "cancelado", float(len(collected)))
            return
        if key == 32: # ESPACIO
            # Efecto visual de que esta procesando
            cv2.putText(frame, "PROCESANDO...", (10, 100), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 255), 3)
            cv2.imshow("Control de Acceso", frame)
            cv2.waitKey(1)
            
            emb = build_embedding(frame)
            if emb is not None:
                collected.append(emb)
                print(f"[OK] Captura {len(collected)}/{N_FOTOS}")
            else:
                print("[WARN] Sin rostro valido; reintenta.")
                
    if collected:
        np.save(os.path.join(out_dir, "embeddings.npy"), np.stack(collected))
        print(f"[OK] Guardados {len(collected)} embeddings.")
        if conn is not None:
            log_event(conn, settings, name, "registro", "exitoso", float(len(collected)))


# --- Verificacion ---
def load_gallery():
    """Carga embeddings por usuario (promediados y normalizados)."""
    gallery = {}
    if not os.path.isdir(DATASET_DIR):
        return gallery
    for name in os.listdir(DATASET_DIR):
        path = os.path.join(DATASET_DIR, name, "embeddings.npy")
        if not os.path.exists(path):
            continue
        try:
            arr = np.load(path)
            if arr.ndim == 2 and arr.shape[0] > 0:
                mean = arr.mean(axis=0)
                n = np.linalg.norm(mean)
                gallery[name] = mean / n if n > 0 else mean
        except Exception as e:
            print(f"[WARN] No se pudo cargar {path}: {e}")
    return gallery


def _record_verification(best_user, best_score, veredicto, expected_class=None):
    """Appendea una fila a SCORES_CSV para analisis de umbral posterior."""
    new_file = not os.path.exists(SCORES_CSV)
    try:
        with open(SCORES_CSV, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["ts", "best_user", "score", "veredicto", "expected_class"])
            w.writerow([
                datetime.now().isoformat(timespec="seconds"),
                best_user or "desconocido",
                f"{best_score:.4f}",
                veredicto,
                expected_class or "",
            ])
    except Exception as e:
        print(f"[WARN] No pude escribir {SCORES_CSV}: {e}")


def analyze_scores():
    """Lee SCORES_CSV y sugiere un UMBRAL separando legit de impostor."""
    if not os.path.exists(SCORES_CSV):
        print(f"[ERROR] No existe {SCORES_CSV}. Corre --verify --label primero.")
        return 1

    legit, impostor, unknown = [], [], []
    with open(SCORES_CSV, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                s = float(row["score"])
            except (KeyError, ValueError):
                continue
            label = (row.get("expected_class") or "").strip().lower()
            if label == "legit":
                legit.append(s)
            elif label == "impostor":
                impostor.append(s)
            else:
                unknown.append(s)

    def _stats(name, arr):
        if not arr:
            print(f"{name:10s}: sin muestras")
            return
        a = sorted(arr)
        n = len(a)
        p10 = a[max(0, int(n * 0.1))]
        p50 = a[n // 2]
        p90 = a[min(n - 1, int(n * 0.9))]
        print(f"{name:10s}: n={n:3d} min={min(a):.3f} p10={p10:.3f} "
              f"p50={p50:.3f} p90={p90:.3f} max={max(a):.3f} mean={sum(a)/n:.3f}")

    print(f"=== Analisis de {SCORES_CSV} ===")
    _stats("legit", legit)
    _stats("impostor", impostor)
    if unknown:
        _stats("sin_etiq", unknown)

    if not (legit and impostor):
        print(f"\n[INFO] Faltan muestras. Corre:")
        print(f"  python -m src.app --verify --label legit     (tu rostro, ~10 veces)")
        print(f"  python -m src.app --verify --label impostor  (otra persona, ~10 veces)")
        return 0

    lo, hi = max(impostor), min(legit)
    if lo < hi:
        mid = (lo + hi) / 2
        print(f"\nClases separadas (sin solapamiento).")
        print(f"  max(impostor)   = {lo:.3f}")
        print(f"  min(legit)      = {hi:.3f}")
        print(f"  UMBRAL sugerido = {mid:.3f}  (punto medio)")
    else:
        print(f"\n[WARN] Solapamiento entre clases.")
        print(f"  min(legit)    = {hi:.3f}")
        print(f"  max(impostor) = {lo:.3f}")
        candidates = sorted(set(legit + impostor))
        best_t, best_err = candidates[0], 10 ** 9
        for t in candidates:
            err = sum(1 for s in legit if s < t) + sum(1 for s in impostor if s >= t)
            if err < best_err:
                best_t, best_err = t, err
        n_total = len(legit) + len(impostor)
        print(f"  UMBRAL sugerido = {best_t:.3f}  "
              f"(minimiza errores: {best_err}/{n_total})")

    print(f"\nActualizar UMBRAL en src/app.py segun la sugerencia.")
    print(f"Despues: python -m src.smoke_test")
    return 0


def verify_frame(conn, settings, frame, expected_class=None):
    """Verifica el frame y devuelve (veredicto, usuario, score)."""
    emb = build_embedding(frame)
    if emb is None:
        log_event(conn, settings, "desconocido", "acceso", "denegado", 0.0)
        _record_verification(None, 0.0, "denegado", expected_class)
        return "denegado", "desconocido", 0.0
    gallery = load_gallery()
    if not gallery:
        print("[WARN] No hay usuarios registrados.")
        log_event(conn, settings, "desconocido", "acceso", "denegado", 0.0)
        _record_verification(None, 0.0, "denegado", expected_class)
        return "denegado", "desconocido", 0.0
    best_user, best_score = None, -1.0
    for user, gvec in gallery.items():
        score = float(np.dot(emb, gvec))
        if score > best_score:
            best_user, best_score = user, score
    veredicto = "permitido" if best_score >= UMBRAL else "denegado"
    usuario_log = best_user if veredicto == "permitido" else (best_user or "desconocido")
    log_event(conn, settings, usuario_log, "acceso", veredicto, best_score)
    _record_verification(best_user, best_score, veredicto, expected_class)
    return veredicto, best_user or "desconocido", best_score

def show_result(frame, veredicto, user, score):
    """Muestra el resultado 3 segundos (verde/rojo)."""
    color = (0, 200, 0) if veredicto == "permitido" else (0, 0, 220)
    if veredicto == "permitido":
        msg = f"ACCESO CONCEDIDO: {user} ({score:.2f})"
    else:
        msg = f"ACCESO DENEGADO ({score:.2f})"
    disp = frame.copy()
    cv2.rectangle(disp, (0, 0), (disp.shape[1], 60), color, -1)
    cv2.putText(disp, msg, (10, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
    cv2.imshow("Control de Acceso", disp)
    cv2.waitKey(3000)


# --- Loop principal ---
def run(register_name=None, verify_only=False, label=None):
    """Punto de entrada de la app con hilos para no congelar la UI."""
    settings = load_settings()
    conn = init_db()
    detector = cv2.CascadeClassifier(CASCADE_PATH)
    if detector.empty():
        print("[ERROR] No se cargo el Haar cascade.")
        return 1
    cap = cv2.VideoCapture(0)
    if not cap.isOpened():
        print("[ERROR] No se pudo abrir la camara.")
        return 1

    # Variables de estado para el hilo de verificacion
    verify_thread = None
    verify_result = [None] # [veredicto, user, score]
    is_processing = False

    def _async_verify(frame_to_verify, expected_class):
        nonlocal verify_result, is_processing
        try:
            v, u, s = verify_frame(conn, settings, frame_to_verify, expected_class=expected_class)
            verify_result[0] = (v, u, s, frame_to_verify)
        except Exception as e:
            print(f"[ERROR] Fallo en verificacion: {e}")
            log_event(conn, settings, "desconocido", "acceso", "error", 0.0)
            verify_result[0] = ("denegado", "error", 0.0, frame_to_verify)

    try:
        start_sync_worker(settings)
        
        if register_name:
            register_user(cap, detector, register_name, conn, settings)
            return 0

        # Menu interactivo o --verify
        while True:
            ok, frame = cap.read()
            if not ok: break
            
            # Deteccion Haar (optimizada: solo si no estamos procesando)
            if not is_processing:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                rect = detect_face_rect(gray, detector)
                if rect is not None:
                    x, y, w, h = rect
                    cv2.rectangle(frame, (x, y), (x + w, y + h), (0, 255, 0), 2)

            # Dibujar UI
            if is_processing:
                cv2.putText(frame, "VERIFICANDO...", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 255), 2)
            elif verify_only:
                cv2.putText(frame, "[ESPACIO] Verificar  [Q] Salir", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
            else:
                cv2.putText(frame, "[R] Registrar  [V] Verificar  [Q] Salir", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)

            cv2.imshow("Control de Acceso", frame)
            key = cv2.waitKey(1) & 0xFF

            # Chequear si el hilo termino
            if is_processing and verify_result[0] is not None:
                v, u, s, original_frame = verify_result[0]
                print(f"[RESULT] {v} user={u} score={s:.3f}")
                show_result(original_frame, v, u, s)
                verify_result[0] = None
                is_processing = False

            if (key == ord('q') or key == ord('Q')):
                break

            if not is_processing:
                if key == 32 and verify_only:
                    is_processing = True
                    verify_thread = threading.Thread(target=_async_verify, args=(frame.copy(), label))
                    verify_thread.start()
                    
                elif (key == ord('r') or key == ord('R')) and not verify_only:
                    # Captura de nombre POR TECLADO en la ventana (sin terminal)
                    user_name = ""
                    while True:
                        ok, input_frame = cap.read()
                        if not ok: break
                        draw_text_input(input_frame, "Nombre: ", user_name)
                        cv2.imshow("Control de Acceso", input_frame)
                        k = cv2.waitKey(1) & 0xFF
                        if k == 13: # ENTER
                            if user_name: register_user(cap, detector, user_name, conn, settings)
                            break
                        elif k == 27: # ESC
                            break
                        elif k == 8: # BACKSPACE
                            user_name = user_name[:-1]
                        elif 32 <= k <= 126:
                            user_name += chr(k)
                            
                elif (key == ord('v') or key == ord('V')) and not verify_only:
                    is_processing = True
                    verify_thread = threading.Thread(target=_async_verify, args=(frame.copy(), None))
                    verify_thread.start()

        return 0
    finally:
        stop_sync_worker()
        cap.release()
        cv2.destroyAllWindows()
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="Control de acceso biometrico facial")
    parser.add_argument("--register", metavar="NOMBRE", help="Registrar usuario y salir")
    parser.add_argument("--verify", action="store_true", help="Modo verificacion directa")
    parser.add_argument("--label", choices=["legit", "impostor"],
                        help="Etiqueta la sesion de --verify para el analisis de umbral")
    parser.add_argument("--analyze-scores", action="store_true",
                        help="Analiza scores.csv y sugiere UMBRAL; no abre camara")
    args = parser.parse_args()
    try:
        if args.analyze_scores:
            return analyze_scores()
        return run(register_name=args.register, verify_only=args.verify, label=args.label)
    except Exception:
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())