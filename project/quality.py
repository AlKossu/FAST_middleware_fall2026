"""
Quality measurement client:
- Subscribes to the vision system's MQTT topics
- Combines the image and the 4 position readings by imageID
- Classifies each position (silver = OK, red = rework, black = scrap, empty)
  with a Gaussian naive Bayes model based on Figure 5 of the assignment
- Cross-checks the result against the PLC piece detection (assignment 1)
- Can record MQTT traffic to a file and replay it for offline development

Usage:
    python quality.py                      # live, print results
    python quality.py --record rec.jsonl   # live, also record raw messages
    python quality.py --replay rec.jsonl   # replay recorded messages
"""

import argparse
import base64
import json
import math
import threading
import time

import paho.mqtt.client as mqtt


BROKER_HOST = "ip"
BROKER_PORT = 1883
TOPIC_IMAGE = "/aut840/quality/image"
TOPIC_POSITIONS = {f"/aut840/quality/p{i}": i for i in range(1, 5)}

## Quality classes
SILVER = "silver"   ## meets quality -> completed
RED = "red"         ## rework
BLACK = "black"     ## scrap
EMPTY = "empty"     ## no piece

## Class model (mean, std) per channel (R, G, B), one model per position.
## The lighting is not even: positions 3 and 4 look clearly brighter than
## 1 and 2, so a silver piece in position 1 is almost as dark as a black
## piece in position 4. That is why one common model was not enough.
## Means from measurements recorded in FASTLab (28.11.2026). The same std
## is used for every class, so a reading goes to the nearest mean.
## Refit with fit_model() if the lighting changes.
STD = 15


def _class(r, g, b):
    return {"r": (r, STD), "g": (g, STD), "b": (b, STD)}


MODEL_BY_POSITION = {
    1: {RED: _class(204, 28, 62), SILVER: _class(84, 105, 83),
        BLACK: _class(36, 57, 35), EMPTY: _class(220, 239, 217)},
    2: {RED: _class(204, 30, 67), SILVER: _class(85, 108, 87),
        BLACK: _class(35, 56, 34), EMPTY: _class(220, 239, 217)},
    3: {RED: _class(204, 52, 81), SILVER: _class(104, 130, 114),
        BLACK: _class(54, 76, 56), EMPTY: _class(220, 239, 217)},
    4: {RED: _class(198, 64, 91), SILVER: _class(123, 151, 136),
        BLACK: _class(64, 87, 68), EMPTY: _class(220, 239, 217)},
}

## Common model, used when the position is not known
MODEL = {
    RED:    {"r": (203, 18), "g": (43, 16),  "b": (75, 12)},
    SILVER: {"r": (101, 18), "g": (126, 14), "b": (109, 17)},
    BLACK:  {"r": (45, 18),  "g": (66, 12),  "b": (46, 14)},
    EMPTY:  {"r": (220, 18), "g": (239, 8),  "b": (217, 12)},
}

## A reading this far (in std units on average) from every class is
## treated as unreliable.
MAX_DISTANCE = 4.0

## Incomplete image sets are dropped after this many seconds
SET_TIMEOUT = 10.0


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def _log_likelihood(rgb, params):
    """Sum of per-channel Gaussian log densities."""
    total = 0.0
    for value, (mean, std) in zip(rgb, (params["r"], params["g"], params["b"])):
        z = (value - mean) / std
        total += -0.5 * z * z - math.log(std * math.sqrt(2 * math.pi))
    return total


def _distance(rgb, params):
    """Average absolute z-score over the channels."""
    return sum(abs(v - m) / s for v, (m, s) in
               zip(rgb, (params["r"], params["g"], params["b"]))) / 3


def classify(rgb, position=None, exclude=()):
    """
    Classify one position reading.
    :param rgb: (r, g, b) tuple
    :param position: 1..4, selects the position specific model
    :param exclude: classes to leave out (e.g. EMPTY when the PLC saw a piece)
    :return: (class, reliable)
    """
    model = MODEL_BY_POSITION.get(position, MODEL)
    candidates = {c: p for c, p in model.items() if c not in exclude}
    best = max(candidates, key=lambda c: _log_likelihood(rgb, candidates[c]))
    reliable = _distance(rgb, candidates[best]) <= MAX_DISTANCE
    return best, reliable


def cross_check(vision_class, rgb, plc_present, position=None):
    """
    Combine the vision result with the PLC piece detection (P1..P4).
    The PLC detection is trusted for presence, vision for colour.
    :return: (final class, flag) where flag is None or a short note
    """
    if plc_present is None:
        return vision_class, None
    if not plc_present:
        if vision_class != EMPTY:
            return EMPTY, "vision saw a piece, PLC did not"
        return EMPTY, None
    if vision_class == EMPTY:
        ## PLC saw a piece: take the most likely piece colour
        colour, _ = classify(rgb, position, exclude=(EMPTY,))
        return colour, "vision saw empty, PLC saw a piece"
    return vision_class, None


def counts(classes):
    """Number of good, rework and scrap pieces from a list of classes."""
    return {
        "good": classes.count(SILVER),
        "rework": classes.count(RED),
        "scrap": classes.count(BLACK),
    }


def fit_model(samples):
    """
    Fit the model from labelled samples, e.g. from a recording.
    :param samples: {class: [(r, g, b), ...]}
    :return: model dict in the same format as MODEL
    """
    model = {}
    for cls, values in samples.items():
        model[cls] = {}
        for i, ch in enumerate("rgb"):
            data = [v[i] for v in values]
            mean = sum(data) / len(data)
            var = sum((x - mean) ** 2 for x in data) / max(len(data) - 1, 1)
            model[cls][ch] = (mean, max(math.sqrt(var), 1.0))
    return model


# ---------------------------------------------------------------------------
# MQTT client
# ---------------------------------------------------------------------------

def _parse(payload):
    """Parse a JSON payload. Returns None if it is not valid JSON."""
    try:
        return json.loads(payload)
    except (ValueError, UnicodeDecodeError):
        return None


class QualityClient:
    """
    Collects the image and the 4 position readings of one imageID.
    When all positions are received, on_measurement(result) is called
    in the MQTT thread. result is a dict:
        image_id, time, positions {1..4: {"rgb", "class", "reliable"}},
        image (bytes or None)
    """

    def __init__(self, on_measurement, record_file=None):
        self.on_measurement = on_measurement
        self.record_file = record_file
        self.lock = threading.Lock()
        self.pending = {}      ## image_id -> partial set
        self.latest = None     ## latest complete measurement
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

    ## --- connection -------------------------------------------------------

    def start(self, host=BROKER_HOST, port=BROKER_PORT):
        self.client.connect(host, port, keepalive=60)
        self.client.loop_start()   ## own thread

    def stop(self):
        self.client.loop_stop()
        self.client.disconnect()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        print(f"MQTT connected: {reason_code}")
        client.subscribe([(TOPIC_IMAGE, 0)] +
                         [(t, 0) for t in TOPIC_POSITIONS])

    def _on_message(self, client, userdata, msg):
        if self.record_file:
            self._record(msg.topic, msg.payload)
        self.handle(msg.topic, msg.payload)

    ## --- message handling (also used by replay) ---------------------------

    def handle(self, topic, payload):
        data = _parse(payload)
        if data is None:
            print(f"Invalid payload on {topic}")
            return

        ## imageID is a string in the image topic and an integer in the
        ## position topics, so normalise it
        image_id = str(data.get("imageID"))

        with self.lock:
            entry = self.pending.setdefault(
                image_id, {"time": time.time(), "positions": {}, "image": None})

            if topic == TOPIC_IMAGE:
                entry["image"] = self._decode_image(data.get("img"))
            elif topic in TOPIC_POSITIONS:
                rgb = (int(data["r_channel"]), int(data["g_channel"]),
                       int(data["b_channel"]))
                position = TOPIC_POSITIONS[topic]
                cls, reliable = classify(rgb, position)
                entry["positions"][position] = {
                    "rgb": rgb, "class": cls, "reliable": reliable}
            else:
                return

            self._drop_old()
            if len(entry["positions"]) < 4:
                return
            result = self.pending.pop(image_id)
            result["image_id"] = image_id
            self.latest = result

        ## Callback outside the lock
        self.on_measurement(result)

    @staticmethod
    def _decode_image(img):
        """The image may arrive as a base64 string or a list of bytes."""
        if img is None:
            return None
        if isinstance(img, str):
            try:
                return base64.b64decode(img)
            except ValueError:
                return img.encode()
        if isinstance(img, list):
            return bytes(img)
        return None

    def _drop_old(self):
        now = time.time()
        for key in [k for k, v in self.pending.items()
                    if now - v["time"] > SET_TIMEOUT]:
            ## The camera publishes images also without a pallet, so only
            ## report sets where some of the positions were received
            if self.pending[key]["positions"]:
                print(f"Incomplete measurement dropped: imageID {key}")
            del self.pending[key]

    ## --- recording --------------------------------------------------------

    def _record(self, topic, payload):
        line = json.dumps({"t": time.time(), "topic": topic,
                           "payload": payload.decode(errors="replace")})
        with self.lock:
            self.record_file.write(line + "\n")
            self.record_file.flush()


def replay(path, client, speed=1.0):
    """Feed recorded messages to a QualityClient with the original timing."""
    with open(path) as f:
        rows = [json.loads(line) for line in f if line.strip()]
    if not rows:
        return
    start = rows[0]["t"]
    t0 = time.time()
    for row in rows:
        delay = (row["t"] - start) / speed - (time.time() - t0)
        if delay > 0:
            time.sleep(delay)
        client.handle(row["topic"], row["payload"].encode())


# ---------------------------------------------------------------------------
# PLC interface (OPC UA), see "MES_DB" in the PLC
# ---------------------------------------------------------------------------

def write_quality_to_plc(opc_client, pallet_id, classes):
    """
    Write the quality result of one pallet to the PLC.
    Measured is written last, because the PLC releases the pallet from
    station 5 when it becomes TRUE.
    :param classes: final classes for positions 1..4
    """
    from opcua import ua

    base = f'ns=3;s="MES_DB"."Pallet"[{pallet_id}]'
    c = counts(classes)

    def write(name, value, vtype):
        node = opc_client.get_node(f"{base}.{name}")
        node.set_value(ua.DataValue(ua.Variant(value, vtype)))

    write('"CompletedProds"', c["good"], ua.VariantType.Int16)
    write('"ReworkProds"', c["rework"], ua.VariantType.Int16)
    write('"ScrapProds"', c["scrap"], ua.VariantType.Int16)
    write('"Measured"', True, ua.VariantType.Boolean)


# ---------------------------------------------------------------------------
# Test run
# ---------------------------------------------------------------------------

def _print_result(result):
    line = ", ".join(
        f"p{i}: {p['class']}{'' if p['reliable'] else ' (?)'} {p['rgb']}"
        for i, p in sorted(result["positions"].items()))
    size = len(result["image"]) if result["image"] else 0
    print(f"imageID {result['image_id']}: {line} | image {size} bytes")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--record", help="record raw messages to a file")
    parser.add_argument("--replay", help="replay a recorded file")
    parser.add_argument("--speed", type=float, default=1.0)
    args = parser.parse_args()

    if args.replay:
        replay(args.replay, QualityClient(_print_result), args.speed)
        return

    record = open(args.record, "a") if args.record else None
    client = QualityClient(_print_result, record)
    client.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("Stopped")
    finally:
        client.stop()
        if record:
            record.close()


if __name__ == "__main__":
    main()
