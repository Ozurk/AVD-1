import csv
import time
import threading
import signal
import sys
from pathlib import Path

import cv2
from flask import Flask, Response, render_template, request, jsonify
from picamera2 import Picamera2
import gpiozero

import object_detection
import hw_servo

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.csv"
TARGETS_PATH = BASE_DIR / "targets.csv"

# Look for webpage.html directly in the same folder as main.py
app = Flask(__name__, template_folder=str(BASE_DIR))


class HeadlessRobotController:
    def __init__(self):
        self.object_detector = object_detection.ObjectDetector()

        self.pan_servo = hw_servo.Servo(channel=1)
        self.tilt_servo = hw_servo.Servo(channel=0)
        self.trigger_pin = gpiozero.OutputDevice(17)

        self.picam2 = Picamera2()
        # Capture in BGR byte order for accurate OpenCV colors & JPEG encoding
        self.picam2.configure(
            self.picam2.create_preview_configuration(
                main={"size": (640, 480), "format": "RGB888"}
            )
        )
        self.picam2.start()

        self.target_options = [
            "squirrle", "People", "Dog", "Cat", "Bird", "Cow", "Bear", "Mouse"
        ]
        self.class_id_map = {
            "squirrle": 80,
            "People": 0,
            "Dog": 18,
            "Cat": 19,
            "Bird": 14,
            "Cow": 19,
            "Bear": 21,
            "Mouse": 64,
        }

        self.target_states = {t: True for t in self.target_options}
        self.sensitivity = 50
        self._load_saved_settings()

        self.trigger = {"Engaged": False, "start_time": 0.0}
        self.frame_lock = threading.Lock()
        self.latest_jpeg = None
        self.running = True

        self.worker_thread = threading.Thread(target=self._detection_loop, daemon=True)
        self.worker_thread.start()

    def _load_saved_settings(self):
        if TARGETS_PATH.exists():
            try:
                with TARGETS_PATH.open("r", newline="", encoding="utf-8") as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        t = row.get("target")
                        if t in self.target_states:
                            self.target_states[t] = row.get("selected", "True") == "True"
            except Exception as e:
                print(f"Could not read targets.csv: {e}")

        self._apply_detector_targets()

        if CONFIG_PATH.exists():
            try:
                with CONFIG_PATH.open("r", newline="", encoding="utf-8") as f:
                    for row in csv.reader(f):
                        if len(row) > 1 and row[0].strip().lower() == "sensitivity":
                            self.sensitivity = int(float(row[1]))
                            break
            except Exception as e:
                print(f"Could not read config.csv: {e}")

    def _apply_detector_targets(self):
        self.object_detector.targets = [
            self.class_id_map[t]
            for t, enabled in self.target_states.items()
            if enabled
        ]

    def engage_trigger(self):
        self.trigger["Engaged"] = True
        self.trigger["start_time"] = time.time()
        self.trigger_pin.on()

    def disengage_trigger(self):
        self.trigger["Engaged"] = False
        self.trigger_pin.off()

    def _detection_loop(self):
        while self.running:
            loop_start = time.time()
            frame = self.picam2.capture_array()

            if frame is not None:
                small_frame = cv2.resize(frame, (320, 240))
                small_frame = cv2.cvtColor(small_frame, cv2.COLOR_RGB2BGR)
                processed_frame, best_center, confidence = self.object_detector.process_frame(small_frame)

                if best_center is not None and confidence > 0.72:
                    target_x, target_y = best_center
                    error_x = target_x - 160
                    error_y = target_y - 120

                    self.pan_servo.move(1 * error_x * 0.1)
                    self.tilt_servo.move(1 * error_y * 0.1)

                    if abs(error_x) < 10 and abs(error_y) < 10:
                        self.pan_servo.relax()
                        self.tilt_servo.relax()

                        if not self.trigger["Engaged"]:
                            self.engage_trigger()

                if self.trigger["Engaged"] and (time.time() - self.trigger["start_time"] >= 2.0):
                    self.disengage_trigger()

                display_frame = processed_frame if processed_frame is not None else small_frame
                ok, buffer = cv2.imencode(".jpg", display_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
                if ok:
                    with self.frame_lock:
                        self.latest_jpeg = buffer.tobytes()

            elapsed = time.time() - loop_start
            if elapsed < 0.03:
                time.sleep(0.03 - elapsed)

    def get_jpeg_frame(self):
        with self.frame_lock:
            return self.latest_jpeg

    def save_targets(self, new_targets: dict):
        for target in self.target_options:
            if target in new_targets:
                self.target_states[target] = bool(new_targets[target])

        with TARGETS_PATH.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["target", "selected"])
            for target, is_selected in self.target_states.items():
                writer.writerow([target, str(is_selected)])

        self._apply_detector_targets()

    def save_sensitivity(self, sensitivity: int):
        self.sensitivity = max(0, min(100, int(sensitivity)))
        try:
            with CONFIG_PATH.open("r", newline="", encoding="utf-8") as f:
                rows = list(csv.reader(f))
        except FileNotFoundError:
            rows = []

        sensitivity_row = None
        for row in rows:
            if row and row[0].strip().lower() == "sensitivity":
                sensitivity_row = row
                break

        if sensitivity_row is None:
            rows.append(["sensitivity", str(self.sensitivity)])
        else:
            if len(sensitivity_row) > 1:
                sensitivity_row[1] = str(self.sensitivity)
            else:
                sensitivity_row.append(str(self.sensitivity))

        with CONFIG_PATH.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(rows)

    def stop(self):
        self.running = False
        if self.worker_thread.is_alive():
            self.worker_thread.join(timeout=1.5)
        self.disengage_trigger()
        self.pan_servo.relax()
        self.tilt_servo.relax()
        try:
            self.picam2.stop()
        except Exception:
            pass


robot: HeadlessRobotController = None


def generate_mjpeg():
    while True:
        frame_bytes = robot.get_jpeg_frame() if robot else None
        if frame_bytes is not None:
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n" + frame_bytes + b"\r\n"
            )
        time.sleep(0.03)


@app.route("/")
def index():
    return render_template(
        "webpage.html",
        targets=robot.target_states,
        sensitivity=robot.sensitivity,
    )


@app.route("/video_feed")
def video_feed():
    return Response(
        generate_mjpeg(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )


@app.route("/api/targets", methods=["POST"])
def update_targets():
    data = request.get_json(silent=True) or {}
    robot.save_targets(data.get("targets", {}))
    return jsonify({"status": "ok", "message": "Targets saved to targets.csv!"})


@app.route("/api/config", methods=["POST"])
def update_config():
    data = request.get_json(silent=True) or {}
    sensitivity = int(data.get("sensitivity", 50))
    robot.save_sensitivity(sensitivity)
    return jsonify({"status": "ok", "message": f"Saved sensitivity: {robot.sensitivity}"})


def handle_shutdown(signum, frame):
    print("\nShutting down robot and web server...")
    if robot is not None:
        robot.stop()
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, handle_shutdown)
    signal.signal(signal.SIGTERM, handle_shutdown)

    robot = HeadlessRobotController()
    app.run(host="0.0.0.0", port=5000, threaded=True, use_reloader=False)
