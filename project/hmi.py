"""
Program description:
Backend of the web HMI for monitoring the FASTLab (RI208) Festo
production line. Runs the middleware (middleware.py) and in addition:

- Stores the quality result of every measured pallet and calculates the
  ISO 22400-2 KPIs (kpi.py). The results are also written to a CSV file.
- Reads the status of the stations (pallet present, pallet ID, stopper)
  and of the pallets ("MES_DB"."Pallet") from the PLC over OPC UA.
- Serves a simple web page (static/index.html) and a JSON interface that
  the page reads every second.

The middleware code is not changed. Its handle_quality() function is
wrapped here, so every result that is written to the PLC is also stored
for the HMI.

Usage:
    python hmi.py          # middleware + HMI (in the lab)
    python hmi.py --demo   # HMI only, with generated data (for testing)
Then open http://localhost:5000 in a browser.
"""

## Standard library: command line arguments, image decoding, time,
## JSON, logging, file paths, random demo data and threads
import argparse
import base64
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import random
import threading
import time

## External libraries: Flask = web server, opcua = PLC connection,
## paho = MQTT connection to the camera
from flask import Flask, jsonify, Response
from opcua import Client
import paho.mqtt.client as mqtt
import requests

## Own modules: KPI calculation, the middleware and the vision client
import kpi
import middleware
import quality


## PROGRAM PARAMETERS:
WEB_HOST = "placeholder"
WEB_PORT = 5000
## How often the station status is read from the PLC (s)
POLL_TIME = 0.5
## Wait time before connecting again if the PLC connection is lost (s)
RECONNECT_DELAY = 5.0
## Number of results shown in the "latest results" table
HISTORY_LENGTH = 10
## Size of the demo order (only used with --demo)
DEMO_ORDER_SIZE = 20
## Quality results are also stored here
LOG_FILE = Path(__file__).parent / "production_log.csv"
## Number of camera images kept in memory for the HMI
IMAGE_BUFFER = 20
## The camera sends JPEG images, they start with these bytes
JPEG_START = b"\xff\xd8"

## Pallets on the line have IDs 1..8
PALLETS = range(1, 9)
## Station numbers and their tasks (Figure 6 of the assignment)
STATIONS = {
    1: "Scrap",
    2: "Rework",
    3: "Loading",
    4: "Identification",
    5: "Quality",
    6: "Completed",
}

## OPC UA nodes for the station and pallet status
## The node IDs are the same as in the PLC (see the OPC UA export).
## ns=3 is the namespace of the PLC variables.
MOTOR = 'ns=3;s="Motor"'


def station_nodes(station):
    """Node IDs of one station: pallet present (B1), stopper (Y1), ID."""
    return {
        "present": f'ns=3;s="{station}0B1"',
        "stopper": f'ns=3;s="{station}0Y1"',
        "pallet": f'ns=3;s="S{station} PALLET_ID"."PalletID"',
    }


def pallet_nodes(pallet):
    """Node IDs of one pallet in "MES_DB"."Pallet"."""
    base = f'ns=3;s="MES_DB"."Pallet"[{pallet}]'
    return {
        "completed": f'{base}."CompletedProds"',
        "rework": f'{base}."ReworkProds"',
        "scrap": f'{base}."ScrapProds"',
        "measured": f'{base}."Measured"',
    }


# ---------------------------------------------------------------------------
# Production data (shared between the threads)
# ---------------------------------------------------------------------------

class ProductionData:
    """
    All data shown in the HMI. The middleware thread, the PLC status
    thread and the web server use this at the same time, so everything
    is done with the lock.

    Who writes what:
    - add_result(): the middleware thread, after every quality check
    - update_plc(): the PLC status thread, every POLL_TIME seconds
    - snapshot(), get_image(): the web server, when the page asks
    """

    ## Everything starts empty (None = not read yet). The web page shows
    ## None as "-" or "no data".
    def __init__(self):
        self.lock = threading.Lock()
        self.start_time = datetime.now(timezone.utc) ##start of the order
        self.log = [] ##quality results, for the KPIs
        self.previous_red = {} ##pallet ID -> positions that were red
        self.image = None ##(image_id, bytes) of the latest measurement
        self.order = {"status": None, "pending": None}
        self.plc_connected = False
        self.motor = None
        self.last_plc_update = None
        ## New order status after a reset from the HMI. It is given to the
        ## middleware with the next quality result (apply_order_update()).
        self.order_update = None

        ## Status of each station, filled by update_plc():
        ## present = pallet at the station (x0B1), pallet = pallet ID,
        ## stopper = x0Y1 (TRUE = releasing the pallet)
        self.stations = {s: {"name": name, "present": None, "pallet": None,
                             "stopper": None}
                         for s, name in STATIONS.items()}
        ## Status of each pallet 1..8:
        ## station / last_station = where the pallet is / was last seen,
        ## classes = last quality result, completed / rework / scrap /
        ## measured = values of "MES_DB"."Pallet"[id] in the PLC
        self.pallets = {p: {"station": None, "last_station": None,
                            "classes": None, "completed": None,
                            "rework": None, "scrap": None, "measured": None,
                            "last_measured": None, "measurements": 0}
                        for p in PALLETS}

    def add_result(self, pallet, classes, measurement, pieces, order):
        """
        Store one quality result (called after the PLC write).
        :param pallet: pallet ID (0 = not identified)
        :param classes: final classes of positions 1..4
        :param measurement: vision measurement from quality.py
        :param pieces: P1..P4 from station 4, or None
        :param order: order status dict of the middleware
        """
        now = datetime.now(timezone.utc)
        with self.lock:
            ## Positions that were red last time are now reworked pieces
            first = kpi.first_pass(classes,
                                   self.previous_red.get(pallet, set()))
            self.previous_red[pallet] = kpi.red_positions(classes)

            ## One row of the production log. rgb and pieces are only for
            ## the web page, the KPIs use classes and first_pass.
            result = {
                "time": now,
                "pallet": pallet,
                "classes": list(classes),
                "first_pass": first,
                "pieces": pieces,
                "rgb": [measurement["positions"][p]["rgb"]
                        for p in range(1, 5)],
                "image_id": measurement["image_id"],
            }
            self.log.append(result)

            ## The image is in the measurement only if it arrived before
            ## the position readings (see ImageCollector)
            if measurement.get("image"):
                self.image = (measurement["image_id"], measurement["image"])
            self.order = {"status": order["status"],
                          "pending": order["pending"]}

            ## Pallet ID 0 = not identified, it has no row in the table
            if pallet in self.pallets:
                self.pallets[pallet]["classes"] = list(classes)
                self.pallets[pallet]["last_measured"] = now
                self.pallets[pallet]["measurements"] += 1

        ## Outside the lock, writing a file can be slow
        write_log_line(result)

    def update_plc(self, motor, stations, pallets):
        """
        Store the values read from the PLC.
        :param motor: conveyor motor running (bool)
        :param stations: {station: {"present", "stopper", "pallet"}}
        :param pallets: {pallet: {"completed", "rework", "scrap", "measured"}}
        """
        with self.lock:
            self.plc_connected = True
            self.motor = motor
            self.last_plc_update = datetime.now(timezone.utc)

            for s, values in stations.items():
                self.stations[s].update(values)

            ## Pallet location: the station where it is now. When the
            ## pallet is moving, only the last station is remembered.
            for p in self.pallets.values():
                p["station"] = None
            for s, values in stations.items():
                pallet = values["pallet"]
                if values["present"] and pallet in self.pallets:
                    self.pallets[pallet]["station"] = s
                    self.pallets[pallet]["last_station"] = s

            ## Counts and Measured flag from "MES_DB"."Pallet"[id]
            for p, values in pallets.items():
                self.pallets[p].update(values)

    ## Called when the PLC connection is lost, the page shows it in red
    def set_plc_connected(self, connected):
        with self.lock:
            self.plc_connected = connected

    def reset(self, status, pending):
        """
        Start a new order after the order was reset from the HMI.
        The KPIs and the latest results start from zero, because the KPIs
        are calculated per order (AOET = time since the order started).
        The pallet table and the rework memory (previous_red) are kept,
        because the pieces on the pallets do not change in a reset.
        The CSV log file is not cleared.
        :param status, pending: order status from the MES server after the reset
        """
        with self.lock:
            self.log = []
            self.start_time = datetime.now(timezone.utc)
            self.order = {"status": status, "pending": pending}
            self.order_update = (status, pending)

    def apply_order_update(self, order):
        """
        Give the new order status to the middleware after a reset.
        The middleware keeps the order status in a local dict of its main()
        and does not report products when pending is 0. After a reset of a
        completed order the dict must be updated, otherwise the products
        of the next pallet would not be reported. The dict is the same
        object that the middleware gives to handle_quality(), so changing
        it here changes it in the middleware too.
        :param order: the order dict of the middleware
        """
        with self.lock:
            update = self.order_update
            self.order_update = None
        if update:
            order["status"], order["pending"] = update

    def snapshot(self):
        """Everything for the web page as a JSON compatible dict."""
        now = datetime.now(timezone.utc)
        ## Before the lock, because get_image() uses the same lock
        shown_image = self.get_image()
        with self.lock:
            elements, kpis = kpi.calculate(self.log, self.start_time, now)

            ## Lists of rows (one dict per pallet), the web page draws one
            ## table row from each. dict(values) makes a copy, so the
            ## stored data is not changed here.
            pallets = []
            for p, values in self.pallets.items():
                row = dict(values)
                row["id"] = p
                row["last_measured"] = iso(values["last_measured"])
                row["status"] = pallet_status(values)
                pallets.append(row)

            stations = []
            for s, values in self.stations.items():
                row = dict(values)
                row["id"] = s
                stations.append(row)

            ## Latest results first: take the last HISTORY_LENGTH results
            ## and reverse the order
            history = []
            for result in self.log[-HISTORY_LENGTH:][::-1]:
                history.append({
                    "time": iso(result["time"]),
                    "pallet": result["pallet"],
                    "classes": result["classes"],
                    "first_pass": result["first_pass"],
                    "pieces": result["pieces"],
                    "rgb": result["rgb"],
                    "image_id": result["image_id"],
                })

            ## This dict is sent to the browser as JSON (/api/status)
            return {
                "time": iso(now),
                "start_time": iso(self.start_time),
                "plc_connected": self.plc_connected,
                "last_plc_update": iso(self.last_plc_update),
                "motor": self.motor,
                "order": dict(self.order, id=middleware.ORDER_ID),
                "kpi_elements": elements,
                "kpis": kpis,
                "stations": stations,
                "pallets": pallets,
                "history": history,
                "image_id": shown_image[0] if shown_image else None,
                ## False = the image of the measured pallet was not
                ## received, the latest camera image is shown instead
                "image_matched": bool(shown_image and self.log and
                                      shown_image[0] == self.log[-1]["image_id"]),
            }

    def get_image(self):
        """
        Image of the latest measured pallet: (image_id, JPEG bytes).
        The image comes with the measurement only if it arrived before the
        position readings, so otherwise it is taken from the camera images
        collected by the HMI (same imageID). If it is not found at all, the
        latest camera image is returned. None if there is no image yet.
        """
        with self.lock:
            if not self.log:
                return None
            image_id = self.log[-1]["image_id"]
            image = self.image

        ## 1. The measurement had a valid JPEG image of the same imageID
        if image and image[0] == image_id and image[1].startswith(JPEG_START):
            return image
        ## 2. The image arrived later, the HMI received it itself
        found = camera.get(image_id)
        if found:
            return image_id, found
        ## 3. Not received (yet): show the latest camera image. The web
        ## page tells that it is not the image of the measured pallet.
        return camera.latest()


def iso(value):
    """datetime -> ISO string for JSON (None stays None)."""
    return value.isoformat() if value else None


def pallet_status(pallet):
    """
    Short status text of a pallet. After the quality check the pallet
    goes 5 -> 6 -> 1 -> 2 -> 3 and waits only where it has pieces, so the
    next stop is the first station still ahead that has work to do.
    The PLC keeps the counts until station 3, so the stations already
    passed are skipped.
    """
    ## Measured is None until the PLC has been read once
    if pallet["measured"] is None:
        return "unknown"
    if not pallet["measured"]:
        return "waiting for quality check"
    ## The pallet is now at one of the dispatching stations
    if pallet["station"] in (1, 2, 6):
        return f"at {STATIONS[pallet['station']].lower()} station " \
               f"(S{pallet['station']})"

    ## Stations after station 5 and the count that makes the pallet wait
    route = [(6, "completed"), (1, "scrap"), (2, "rework")]
    ## Remove the stations that the pallet has already passed
    ## e.g. last_station 6 -> only S1 and S2 are still ahead
    stations = [s for s, _ in route]
    if pallet["last_station"] in stations:
        route = route[stations.index(pallet["last_station"]) + 1:]
    ## The first station ahead where the pallet has pieces to unload
    for station, count in route:
        if pallet[count]:
            return f"to {STATIONS[station].lower()} station (S{station})"
    return "to loading station (S3)"


def write_log_line(result):
    """
    Append one quality result to the CSV log file, e.g.
    2026-12-02T08:00:00+00:00;2;15;silver;red;black;empty;[True, True, True, True]
    """
    ## The header line is written only when the file is created.
    ## ; is used as the separator, so the file opens in Excel with
    ## Finnish settings too.
    new_file = not LOG_FILE.exists()
    try:
        with open(LOG_FILE, "a") as f:
            if new_file:
                f.write("time;pallet;image_id;p1;p2;p3;p4;first_pass\n")
            f.write(f"{result['time'].isoformat()};{result['pallet']};"
                    f"{result['image_id']};{';'.join(result['classes'])};"
                    f"{result['first_pass']}\n")
    ## e.g. the file is open in Excel: the result is still in memory
    except OSError as e:
        print(f"HMI: result not written to the log file: {e}")


## The one data object of the program
data = ProductionData()


# ---------------------------------------------------------------------------
# Middleware connection
# ---------------------------------------------------------------------------

## The original function of the middleware
original_handle_quality = middleware.handle_quality


def handle_quality_hmi(opc_client, session, order, pallet, measurement,
                       pieces):
    """
    Same as middleware.handle_quality(), but the result is also stored
    for the HMI. If the original function fails, nothing is stored
    (the middleware tries again with the next measurement).

    The parameters and the return value are the same as in the original
    function, so the middleware does not notice any difference.
    """
    ## 0. If the order was reset from the HMI, update the order status of
    ## the middleware first
    try:
        data.apply_order_update(order)
    except Exception as e:
        print(f"HMI: order status not updated: {e}")
    ## 1. The original function: cross-check, PLC write, MES reporting
    classes = original_handle_quality(opc_client, session, order, pallet,
                                      measurement, pieces)
    ## 2. Store a copy of the result for the HMI and the KPIs
    try:
        data.add_result(pallet, classes, measurement, pieces, order)
    except Exception as e:
        ## The HMI must not stop the production
        print(f"HMI: result not stored: {e}")
    ## 3. Return the same result, so the middleware works as before
    return classes


## middleware.main() calls handle_quality() through the module, so the
## wrapper is used without changing middleware.py
middleware.handle_quality = handle_quality_hmi


# ---------------------------------------------------------------------------
# PLC status (own OPC UA connection, only reads)
# ---------------------------------------------------------------------------

def read_plc_status():
    """
    Read the station and pallet status from the PLC forever.
    Runs in its own thread (started in main()).
    """
    ## Own OPC UA connection, separate from the middleware connection,
    ## so the HMI can never disturb the production. The outer loop
    ## connects again if the connection is lost.
    while True:
        client = Client(middleware.OPC_SERVER)
        try:
            client.connect()
            print("HMI: connected to the PLC")
            ## Get the node objects once, then only read their values.
            ## stations = {1: {"present": node, "stopper": node, ...}, ...}
            motor = client.get_node(MOTOR)
            stations = {s: {k: client.get_node(n)
                            for k, n in station_nodes(s).items()}
                        for s in STATIONS}
            pallets = {p: {k: client.get_node(n)
                           for k, n in pallet_nodes(p).items()}
                       for p in PALLETS}

            ## Read all values and store them, every POLL_TIME seconds.
            ## Same structure as above, but with values instead of nodes.
            while True:
                station_values = {s: {k: n.get_value()
                                      for k, n in nodes.items()}
                                  for s, nodes in stations.items()}
                pallet_values = {p: {k: n.get_value()
                                     for k, n in nodes.items()}
                                 for p, nodes in pallets.items()}
                data.update_plc(motor.get_value(), station_values,
                                pallet_values)
                time.sleep(POLL_TIME)

        ## Any error (network, PLC stopped...): wait and connect again
        except Exception as e:
            print(f"HMI: PLC status not available: {e}")
            data.set_plc_connected(False)
        finally:
            try:
                client.disconnect()
            except Exception:
                pass
        time.sleep(RECONNECT_DELAY)


# ---------------------------------------------------------------------------
# Camera images (own MQTT connection, only for the HMI)
# ---------------------------------------------------------------------------

def decode_image(img):
    """
    Decode the img field of the camera message to bytes.
    :param img: base64 string (also as "data:image/jpeg;base64,...")
                or a list of byte values
    :return: bytes, or None if it can not be decoded
    """
    ## base64 text. A data URL has a "data:image/jpeg;base64," prefix
    ## before the base64 data, it is removed first.
    if isinstance(img, str):
        if img.startswith("data:") and "," in img:
            img = img.split(",", 1)[1]
        try:
            return base64.b64decode(img)
        except ValueError:
            return None
    ## A list of numbers 0..255, e.g. [255, 216, 255, ...]
    if isinstance(img, list):
        try:
            return bytes(img)
        except (ValueError, TypeError):
            return None
    return None


class ImageCollector:
    """
    Receives the JPEG images of the camera for the HMI.
    quality.py completes a measurement when the 4 position readings have
    arrived. The image message is much bigger and can arrive after them,
    and then the measurement has no image. That is why the HMI subscribes
    to the image topic itself and keeps the latest images by imageID.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.images = {} ##imageID -> JPEG bytes, oldest first
        self.warned = False ##"not a JPEG" is printed only once
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

    ## Same broker as the vision client of the middleware
    def start(self):
        try:
            self.client.connect(quality.BROKER_HOST, quality.BROKER_PORT,
                                keepalive=60)
        except Exception as e:
            ## The HMI must not stop the production
            print(f"HMI: camera images not available: {e}")
            return
        self.client.loop_start() ##own thread, reconnects automatically

    ## Called by paho after (re)connecting: subscribe to the image topic
    ## only, the position readings are handled by quality.py
    def _on_connect(self, client, userdata, flags, reason_code, properties):
        client.subscribe(quality.TOPIC_IMAGE)

    ## Called by paho in its own thread for every image message.
    ## The message is JSON: {"imageID": "...", "img": ...}
    def _on_message(self, client, userdata, msg):
        try:
            message = json.loads(msg.payload)
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(message, dict):
            return

        ## Only JPEG images are stored (the camera sends JPEG)
        image = decode_image(message.get("img"))
        if not image or not image.startswith(JPEG_START):
            if not self.warned:
                print("HMI: camera image is not a JPEG image, not shown")
                self.warned = True
            return

        ## imageID is normalised to a string like in quality.py
        with self.lock:
            self.images[str(message.get("imageID"))] = image
            ## Keep only the newest IMAGE_BUFFER images, a dict keeps the
            ## insertion order, so the first key is the oldest image
            while len(self.images) > IMAGE_BUFFER:
                del self.images[next(iter(self.images))]

    def get(self, image_id):
        """JPEG bytes of the given imageID, or None."""
        with self.lock:
            return self.images.get(str(image_id))

    def latest(self):
        """(image_id, JPEG bytes) of the latest image, or None."""
        with self.lock:
            if not self.images:
                return None
            image_id = list(self.images)[-1]
            return image_id, self.images[image_id]


## Camera images for the HMI, started in main()
camera = ImageCollector()


# ---------------------------------------------------------------------------
# Demo data (testing the HMI without the production line)
# ---------------------------------------------------------------------------

def demo():
    """
    Generate random quality results and station states.
    Used with --demo to test the web page without the PLC, MQTT and the
    MES server. The data goes to the same functions as the real data
    (add_result() and update_plc()), so the page works the same way.
    """
    ## Silver is the most common result, like on the real line
    classes_to_choose = [quality.SILVER] * 5 + [quality.RED] * 2 + \
                        [quality.BLACK, quality.EMPTY]
    image_id = 0
    order = {"status": "Demo", "pending": DEMO_ORDER_SIZE}
    ## 4 pallets on the line, at most one pallet per station
    location = {1: 1, 2: 3, 3: 4, 4: 6}
    counts = {p: {"completed": 0, "rework": 0, "scrap": 0, "measured": False}
              for p in PALLETS}

    while True:
        ## Move one pallet to the next station (3 -> 4 -> 5 -> 6 -> 1 -> 2)
        ## if the next station is free
        pallet = random.choice(list(location))
        next_station = location[pallet] % 6 + 1
        if next_station in location.values():
            time.sleep(1)
            continue
        location[pallet] = next_station

        ## Station 3 (loading): the PLC resets the counts of the pallet
        if location[pallet] == 3:
            counts[pallet] = {"completed": 0, "rework": 0, "scrap": 0,
                              "measured": False}
        ## Station 5 (quality): make a random result like the middleware
        ## would. The RGB values are the model means of quality.py.
        if location[pallet] == 5:
            image_id += 1
            classes = [random.choice(classes_to_choose) for _ in range(4)]
            model = quality.MODEL_BY_POSITION
            measurement = {
                "image_id": str(image_id),
                "image": None,
                "positions": {p: {"rgb": tuple(model[p][c][ch][0]
                                               for ch in "rgb")}
                              for p, c in enumerate(classes, start=1)},
            }
            ## Order reset from the HMI, like in handle_quality_hmi()
            data.apply_order_update(order)
            order["pending"] = max(order["pending"]
                                   - classes.count(quality.SILVER), 0)
            data.add_result(pallet, classes, measurement,
                            [c != quality.EMPTY for c in classes], order)
            c = quality.counts(classes)
            counts[pallet] = {"completed": c["good"], "rework": c["rework"],
                              "scrap": c["scrap"], "measured": True}

        ## Station states like they would be read from the PLC
        stations = {}
        for s in STATIONS:
            here = [p for p in location if location[p] == s]
            stations[s] = {"present": bool(here),
                           "pallet": here[0] if here else 0,
                           "stopper": random.random() < 0.2}
        data.update_plc(True, stations, counts)
        time.sleep(1)


# ---------------------------------------------------------------------------
# Web server
# ---------------------------------------------------------------------------

## The files in the static folder (index.html, hmi.js) are served from
## the root of the web server, e.g. http://localhost:5000/hmi.js
app = Flask(__name__, static_folder="static", static_url_path="")


## Web page
@app.route("/")
def index():
    return app.send_static_file("index.html")


## All data for the web page as JSON, the page reads this every second
@app.route("/api/status")
def status():
    return jsonify(data.snapshot())


@app.route("/api/image")
def image():
    """
    Image of the latest quality measurement (JPEG). The web page loads it
    with <img src="/api/image?id=...">, the id only makes the browser load
    the image again when it changes.
    """
    latest = data.get_image()
    if latest is None:
        return Response("No image yet", status=404)

    image_bytes = latest[1]
    ## The image format is not told in the assignment, so check it from
    ## the first bytes
    if image_bytes[:4] == b"\x89PNG":
        mimetype = "image/png"
    elif image_bytes[:2] == b"BM":
        mimetype = "image/bmp"
    else:
        mimetype = "image/jpeg"
    return Response(image_bytes, mimetype=mimetype,
                    headers={"Cache-Control": "no-store"})


@app.route("/api/reset", methods=["POST"])
def reset():
    """
    Reset the order from the web page (Reset order button).
    Sends the same reset message to the MES server as the middleware at
    the start (middleware.reset_order()), reads the new order status and
    starts new KPIs. Uses its own HTTP session, so the middleware session
    is not used from two threads at the same time.
    :return: JSON {"ok": true, "status", "pending"} or {"ok": false, "error"}
    """
    if app.config.get("DEMO"):
        ## No MES server in the demo, only restart the demo order
        status, pending = "Demo", DEMO_ORDER_SIZE
    else:
        try:
            with requests.Session() as session:
                middleware.reset_order(session)
                status, pending = middleware.get_status(session)
        except Exception as e:
            ## e.g. MES server not reachable or an invalid answer
            print(f"HMI: order reset failed: {e}")
            return jsonify(ok=False, error=str(e)), 500

    data.reset(status, pending)
    print(f"HMI: order {middleware.ORDER_ID} reset from the web page")
    return jsonify(ok=True, status=status, pending=pending)


def run_web_server():
    ## Do not print every HTTP request, the middleware prints are
    ## more important
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    app.run(host=WEB_HOST, port=WEB_PORT)


def main():
    ## python hmi.py --demo = test the web page without the line
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true",
                        help="generated data, no PLC or MQTT needed")
    args = parser.parse_args()
    ## The reset button works differently in the demo (no MES server)
    app.config["DEMO"] = args.demo

    ## Daemon threads stop automatically when the main thread ends
    threading.Thread(target=run_web_server, daemon=True).start()
    print(f"HMI: open http://localhost:{WEB_PORT} in a browser")

    if args.demo:
        threading.Thread(target=demo, daemon=True).start()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("Program stopped")
        return

    ## Production mode: PLC status thread, camera images (MQTT thread)
    threading.Thread(target=read_plc_status, daemon=True).start()
    camera.start()
    ## The middleware runs in the main thread, so Ctrl+C stops it as before
    middleware.main()


if __name__ == "__main__":
    main()
