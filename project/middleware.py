"""
Program description:
Middleware between Tampere University's FASTLab (RI208) Festo production
line and a course specific HTTP server simulating a MES system. Extends the
assignment 1 middleware with quality management:

- Station 4: when a pallet leaves, its ID and piece positions (P1..P4) are
  read from the PLC over OPC UA and stored.
- Station 5: when the PLC requests a measurement, the next complete vision
  measurement is taken from MQTT (quality.py), cross-checked with the
  station 4 piece positions and written to the PLC. The PLC uses the counts
  to dispatch the pallet (scrap, rework and completed stations).
- Products that pass the quality check are reported to the MES HTTP server.
  All XML messages are validated against the schemas in the xsd folder.

The program keeps running after the order is completed, because the
quality and KPI data is still needed. Only the HTTP reporting stops.
"""

from datetime import datetime, timezone
from pathlib import Path
import threading
import time

from opcua import Client
from lxml import etree
import requests

import quality


OPC_SERVER = "opc.tcp://localhost:4840"
HTTP_SERVER = "placeholder"

## User and group info:
USER = "Aleksi Koskela"
GROUP_ID = 3

## PROGRAM PARAMETERS:
## The order that we are "fulfilling" with the same ID as our group
ORDER_ID = GROUP_ID
## Delay for reading the piece positions after the pallet has left station 4
SEND_DELAY = 0.5
## Do we want to reset the order on startup?
RESET_ON_START = True
## Only use vision measurements that started this long after the pallet
## stopped at station 5, so the image is not taken of a moving pallet
SETTLE_TIME = 1.0
## A second departure of the same pallet from station 4 within this time
## is a limit switch bounce and is ignored
DEPARTURE_DEBOUNCE = 2.0

## OPC UA nodes
S4_PALLET_PRESENT = 'ns=3;s="S4 PALLET_ID"."x0B1"'
S4_PALLET_ID = 'ns=3;s="S4 PALLET_ID"."PalletID"'
S4_POSITIONS = [f'ns=3;s="S4 PIECE_COUNTER"."P{i}"' for i in range(1, 5)]
## Measured times of the piece counter, only printed for troubleshooting
S4_TIMES = [f'ns=3;s="S4 PIECE_COUNTER"."{t}"'
            for t in ("T12", "T23", "T34", "T45", "T25")]
QUALITY_REQUEST = 'ns=3;s="MES_DB"."Quality"."Request"'
QUALITY_PALLET_ID = 'ns=3;s="MES_DB"."Quality"."PalletID"'

## XML schemas for validating the HTTP messages
XSD_DIR = Path(__file__).parent / "xsd"
## Parser that does not resolve external entities or use the network
XML_PARSER = etree.XMLParser(resolve_entities=False, no_network=True)


def load_schema(name):
    return etree.XMLSchema(etree.parse(str(XSD_DIR / name), XML_PARSER))


RESET_SCHEMA = load_schema("order_reset_request.xsd")
PRODUCT_SCHEMA = load_schema("product.xsd")
STATUS_SCHEMA = load_schema("order_status.xsd")


class Subscriber:
    """
    OPC UA data change handler. Only stores the events, all reading and
    writing is done in the main loop (the opcua library must not be called
    from inside the subscription callback).
    """

    def __init__(self, s4_id_node, s4_present_node, request_node):
        self.lock = threading.Lock()
        self.s4_id_node = s4_id_node
        self.s4_present_node = s4_present_node
        self.request_node = request_node

        self.s4_pallet = None ##ID of the pallet at station 4
        self.s4_present = None ##Station 4 B1 value
        self.departures = [] ##(pallet ID, time) of pallets that left station 4
        self.last_departure = None ##last accepted departure (pallet ID, time)
        self.request = False ##Station 5 measurement request
        self.request_time = None ##Time when the request was raised

    def datachange_notification(self, node, value, data):
        with self.lock:
            ## PalletID is published when the pallet arrives at station 4.
            ## It is stored here, because the next pallet may already
            ## overwrite it before the positions are read.
            if node == self.s4_id_node:
                self.s4_pallet = value

            ## Pallet leaves station 4. The B1 limit switch can bounce when
            ## the pallet leaves, so a second departure of the same pallet
            ## within DEPARTURE_DEBOUNCE seconds is ignored.
            elif node == self.s4_present_node:
                if self.s4_present and not value:
                    now = time.time()
                    last = self.last_departure
                    if (last is None or last[0] != self.s4_pallet
                            or now - last[1] > DEPARTURE_DEBOUNCE):
                        self.departures.append((self.s4_pallet, now))
                        self.last_departure = (self.s4_pallet, now)
                    else:
                        print(f"Station 4: B1 bounce ignored "
                              f"(pallet {self.s4_pallet})")
                self.s4_present = value

            ## Station 5 measurement request
            elif node == self.request_node:
                if value and not self.request:
                    self.request_time = time.time()
                self.request = bool(value)


# ---------------------------------------------------------------------------
# HTTP / MES server
# ---------------------------------------------------------------------------

def send_xml(session, method, url, request, schema):
    """Validate an XML message and send it with the given HTTP method."""

    ## Raises etree.DocumentInvalid if the message does not match the schema
    schema.assertValid(request)

    response = session.request(method, url, data=etree.tostring(
        request, xml_declaration=True, encoding="UTF-8"),
        headers={"Content-Type": "application/xml"},
        timeout=10
        )
    response.raise_for_status()


def reset_order(session):
    """Send a message to the HTTP server to reset the order list."""

    request = etree.Element("OrderResetRequest")
    etree.SubElement(request, "Person").text = USER
    etree.SubElement(request, "GroupID").text = str(GROUP_ID)
    etree.SubElement(request, "OrderID").text = str(ORDER_ID)

    send_xml(session, "PUT", f"{HTTP_SERVER}/order/{ORDER_ID}/reset",
             request, RESET_SCHEMA)
    print(f"Order {ORDER_ID} has been reset.")


def get_status(session):
    """
    Get the order status from the HTTP server.
    :return: (status, pending)
    :raises ValueError: if the response is not valid
    """

    response = session.get(f"{HTTP_SERVER}/order/{ORDER_ID}/status",
                           headers={"Accept": "application/xml"},
                           timeout=10)
    response.raise_for_status()

    try:
        document = etree.fromstring(response.content, XML_PARSER)
    except etree.XMLSyntaxError as e:
        raise ValueError(f"Status response is not XML: {e}")

    if not STATUS_SCHEMA.validate(document):
        raise ValueError(f"Invalid status response: {STATUS_SCHEMA.error_log}\n"
                         f"{response.text}")

    status = document.findtext("Status")
    pending = document.findtext("Pending")
    if status is None or pending is None:
        raise ValueError(f"Status or Pending missing:\n{response.text}")

    return status, int(pending)


def send_product(session, pallet, position, timestamp):
    """Report one completed product to the HTTP server."""

    product = etree.Element("Product")
    etree.SubElement(product, "Pallet").text = str(pallet)
    etree.SubElement(product, "Position").text = str(position)
    etree.SubElement(product, "status").text = "Completed"
    etree.SubElement(product, "completion_timestamp").text = \
        timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")

    send_xml(session, "POST", f"{HTTP_SERVER}/order/{ORDER_ID}/product",
             product, PRODUCT_SCHEMA)
    print(f"Product sent: Pallet {pallet}, Position {position}")


# ---------------------------------------------------------------------------
# Quality handling
# ---------------------------------------------------------------------------

def handle_quality(opc_client, session, order, pallet, measurement, pieces):
    """
    Combine the vision measurement with the station 4 piece positions,
    write the result to the PLC and report the good products.
    :param order: dict with "status" and "pending", updated here
    :param pieces: P1..P4 from station 4, or None if not known
    :return: final classes for positions 1..4
    """

    ## If the piece counter found no pieces at all, its timing did not
    ## match any row (or the pallet is empty). Vision is then used alone,
    ## because an empty position is easy to recognise from the colour.
    if pieces is not None and not any(pieces):
        print(f"Pallet {pallet}: station 4 found no pieces, using vision only")
        pieces = None

    classes = []
    for position in range(1, 5):
        reading = measurement["positions"][position]
        present = pieces[position - 1] if pieces else None
        final, note = quality.cross_check(reading["class"], reading["rgb"],
                                          present, position)
        if note:
            print(f"Pallet {pallet} position {position}: {note}")
        classes.append(final)

    ## Write the result first, so the pallet can continue
    quality.write_quality_to_plc(opc_client, pallet, classes)
    rgb = [measurement["positions"][p]["rgb"] for p in range(1, 5)]
    print(f"Pallet {pallet} quality: {classes} -> "
          f"{quality.counts(classes)} RGB {rgb}")

    ## Report products that passed the quality check
    if pallet < 1:
        print("Pallet not identified, products not reported")
        return classes

    now = datetime.now(timezone.utc)
    for position, cls in enumerate(classes, start=1):
        if cls != quality.SILVER:
            continue
        if order["pending"] <= 0:
            break
        try:
            send_product(session, pallet, position, now)
            order["pending"] -= 1
        except (requests.RequestException, etree.DocumentInvalid) as e:
            print(f"Product not sent: {e}")

    try:
        order["status"], order["pending"] = get_status(session)
        print(f"Order {ORDER_ID}: {order['status']}, "
              f"pending {order['pending']}")
    except (requests.RequestException, ValueError) as e:
        print(f"Order status not updated: {e}")

    return classes


def main():
    client = Client(OPC_SERVER)
    client.connect()

    vision = quality.QualityClient(lambda result: None)
    vision.start()

    try:
        s4_present = client.get_node(S4_PALLET_PRESENT)
        s4_id = client.get_node(S4_PALLET_ID)
        s4_positions = [client.get_node(n) for n in S4_POSITIONS]
        s4_times = [client.get_node(n) for n in S4_TIMES]
        request = client.get_node(QUALITY_REQUEST)
        request_pallet = client.get_node(QUALITY_PALLET_ID)

        with requests.Session() as session:

            if RESET_ON_START:
                reset_order(session)

            order = {"status": None, "pending": 0}
            try:
                order["status"], order["pending"] = get_status(session)
                print(f"Order {ORDER_ID}: {order['status']}, "
                      f"pending {order['pending']}")
            except (requests.RequestException, ValueError) as e:
                print(f"Order status not available: {e}")

            subscriber = Subscriber(s4_id, s4_present, request)
            subscription = client.create_subscription(100, subscriber)
            subscription.subscribe_data_change(s4_id)
            subscription.subscribe_data_change(s4_present)
            subscription.subscribe_data_change(request)

            pieces = {} ##pallet ID -> [P1..P4] from station 4
            handled_request = None ##request_time of the last handled request
            failed_image = None ##measurement that failed, wait for a new one
            production_log = [] ##quality results, for the KPIs

            ## Main program loop, runs until stopped with Ctrl+C
            while True:
                time.sleep(0.1)
                now = time.time()

                ## Station 4: read the piece positions SEND_DELAY after
                ## the pallet has left
                with subscriber.lock:
                    due = [d for d in subscriber.departures
                           if now - d[1] >= SEND_DELAY]
                    subscriber.departures = [d for d in subscriber.departures
                                             if now - d[1] < SEND_DELAY]
                for pallet, _ in due:
                    if not pallet:
                        print("Pallet left station 4 without an ID, skipped")
                        continue
                    pieces[pallet] = [n.get_value() for n in s4_positions]
                    times = [n.get_value() for n in s4_times]
                    print(f"Station 4: pallet {pallet} pieces {pieces[pallet]}"
                          f" T12,T23,T34,T45,T25 = {times}")

                ## Station 5: wait for a vision measurement that started
                ## after the request, so it is taken of this pallet
                with subscriber.lock:
                    req, req_time = subscriber.request, subscriber.request_time
                if not req or req_time == handled_request:
                    continue
                measurement = vision.latest
                if (measurement is None
                        or measurement["time"] < req_time + SETTLE_TIME
                        or measurement["image_id"] == failed_image):
                    continue

                pallet = request_pallet.get_value()
                try:
                    classes = handle_quality(client, session, order, pallet,
                                             measurement, pieces.get(pallet))
                except Exception as e:
                    ## Keep running, the pallet waits at station 5 and
                    ## the next measurement (about 5 s later) is tried
                    print(f"Quality handling failed: {e}")
                    failed_image = measurement["image_id"]
                    continue
                handled_request = req_time

                production_log.append({
                    "time": datetime.now(timezone.utc),
                    "pallet": pallet,
                    "classes": classes,
                    "pieces": pieces.get(pallet),
                    "image_id": measurement["image_id"],
                })

    except KeyboardInterrupt:
        print("Program stopped")

    finally:
        vision.stop()
        client.disconnect()


if __name__ == "__main__":
    main()
