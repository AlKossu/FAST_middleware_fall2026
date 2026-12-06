"""
KPI calculation according to the standard ISO 22400-2.

This module only does calculations. It does not read the PLC or MQTT.
hmi.py stores every quality result (the classes of the 4 positions of a
pallet) in a list, the "production log", and calls calculate() with it
every time the web page asks for new data.

KPI elements (names from ISO 22400-2):
    PQ   Produced quantity: all inspected pieces (good + rework + scrap).
         Empty positions are not pieces, so they are not counted.
    GQ   Good quantity: silver pieces
    SQ   Scrap quantity: black pieces
    RQ   Rework quantity: red pieces
    IPQ  Inspected part quantity: every piece goes through station 5,
         so this is the same as PQ
    GPQ  Good part quantity at the first inspection: silver pieces that
         were not reworked before (the position was not red the last time
         the same pallet was measured)
    AOET Actual order execution time: time since the order was started

KPIs:
    Throughput rate  = PQ / AOET     (pieces per minute)
    Quality ratio    = GQ / PQ
    First pass yield = GPQ / IPQ
    Scrap ratio      = SQ / PQ
    Rework ratio     = RQ / PQ

Note: a reworked piece is inspected again, so it is counted again in PQ.

Example: pallet 2 is measured twice.
    1st measurement: P1 red, P2 silver, P3 black, P4 empty
    2nd measurement: P1 silver (reworked), P2..P4 new pieces, all silver
    -> PQ = 7, GQ = 5, RQ = 1, SQ = 1, GPQ = 4 (P1 of the 2nd measurement
       is not counted, because it was red before)
"""

import quality


def ratio(part, total):
    """
    Return part / total, or None if there is nothing to divide by.
    None is shown as "-" on the web page, so the page does not show 0 %
    before any pieces have been measured.
    """
    if total <= 0:
        return None
    return part / total


def elements(log, start_time, now):
    """
    Count the KPI elements from the production log.
    :param log: list of results, each a dict with "classes" (4 classes)
                and "first_pass" (4 booleans)
    :param start_time: datetime when the order was started
    :param now: datetime of the calculation
    :return: dict of the KPI elements
    """
    ## Counters: good, scrap, rework and good at the first inspection
    gq = sq = rq = gpq = 0

    ## Go through every measured pallet and every position on it.
    ## classes and first_pass are both lists of 4 values (positions 1..4),
    ## so zip() gives the class and the first pass flag of one position.
    for result in log:
        for cls, first in zip(result["classes"], result["first_pass"]):
            if cls == quality.SILVER:
                gq += 1
                ## A silver piece is counted in GPQ only if it was not
                ## reworked before
                if first:
                    gpq += 1
            elif cls == quality.BLACK:
                sq += 1
            elif cls == quality.RED:
                rq += 1
            ## quality.EMPTY = no piece in the position, not counted

    ## Every piece is either good, rework or scrap
    pq = gq + sq + rq
    return {
        "PQ": pq,
        "GQ": gq,
        "SQ": sq,
        "RQ": rq,
        "IPQ": pq,
        "GPQ": gpq,
        ## Time since the start of the order in seconds
        "AOET": (now - start_time).total_seconds(),
        ## Not an ISO element, only shown on the web page
        "pallets": len(log),
    }


def calculate(log, start_time, now):
    """
    Calculate the KPIs.
    :return: (elements, kpis), ratios are 0..1 or None if no pieces yet
    """
    e = elements(log, start_time, now)

    ## Throughput rate in pieces per minute
    minutes = e["AOET"] / 60
    throughput = e["PQ"] / minutes if minutes > 0 else None

    ## The ratios are 0..1, the web page shows them as percentages
    kpis = {
        "throughput_rate": throughput,
        "quality_ratio": ratio(e["GQ"], e["PQ"]),
        "first_pass_yield": ratio(e["GPQ"], e["IPQ"]),
        "scrap_ratio": ratio(e["SQ"], e["PQ"]),
        "rework_ratio": ratio(e["RQ"], e["PQ"]),
    }
    return e, kpis


def first_pass(classes, previous_red):
    """
    Find out which pieces are measured for the first time.
    A red piece goes to the rework station (S2) and stays on the pallet in
    the same position. So if a position was red the last time the pallet
    was measured, the piece in that position now is a reworked piece.
    :param classes: classes of positions 1..4
    :param previous_red: positions (1..4) that were red (rework) the last
                         time this pallet was measured
    :return: list of 4 booleans, True = first inspection of the piece
    """
    ## e.g. previous_red = {1} -> [False, True, True, True]
    return [position not in previous_red
            for position in range(1, len(classes) + 1)]


def red_positions(classes):
    """
    Positions (1..4) that go to rework.
    hmi.py stores these for each pallet, and they are given to
    first_pass() when the same pallet is measured the next time.
    :return: set of positions, e.g. ["red", "silver", "red", "empty"] -> {1, 3}
    """
    return {position for position, cls in enumerate(classes, start=1)
            if cls == quality.RED}
