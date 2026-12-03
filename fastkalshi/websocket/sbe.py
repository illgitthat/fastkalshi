"""Kalshi's binary (Simple Binary Encoding) WebSocket data, schema v1.

``decode`` turns an order book frame (templates 1-3) into the dict Kalshi's
JSON feed sends for the same event, so one handler serves both encodings.
Layouts: https://docs.kalshi.com/websockets/kalshi-predictions-sbe-v1.xml
"""

import struct

SUBPROTOCOL = "kalshi.predictions.sbe.v1"

_HEADER = struct.Struct("<4H")  # blockLength, templateId, schemaId, version
# After the header: sid, seq, sendingTsMs, requestId, clock.
_DELIVERY = struct.Struct("<QQqQQ")
_SNAPSHOT = struct.Struct("<B16s")  # marketIdPresent, marketId
_DELTA = struct.Struct("<16sHqBq")  # marketId, price, delta, side, updatedTsMs
_GROUP = struct.Struct("<HI")  # blockLength, numInGroup
_LEVEL = struct.Struct("<Hq")  # price, quantity
_LENGTH = struct.Struct("<I")
_SUBACCOUNT = struct.Struct("<q")
_NULL_INT64 = -(2**63)
_SIDES = {1: "yes", 2: "no"}
# 10,000 price units are one dollar: the JSON feed's four-decimal strings.
_PRICES = tuple(f"{price / 10000:.4f}" for price in range(10001))

SNAPSHOT, DELTA, OWNER_DELTA = 1, 2, 3
# The fixed block of each v1 template; a later version may only append to it.
_BLOCKS = {SNAPSHOT: 57, DELTA: 75, OWNER_DELTA: 83}


class DecodeError(ValueError):
    pass


def _uuid(octets: bytes) -> str:
    text = octets.hex()
    return f"{text[:8]}-{text[8:12]}-{text[12:16]}-{text[16:20]}-{text[20:]}"


def _quantity(centicontracts: int) -> str:
    """100 units are one contract: the JSON feed's two-decimal strings."""
    whole, cents = divmod(abs(centicontracts), 100)
    return f"{'-' if centicontracts < 0 else ''}{whole}.{cents:02d}"


def _text(frame: bytes, offset: int) -> tuple[str, int]:
    (length,) = _LENGTH.unpack_from(frame, offset)
    start = offset + _LENGTH.size
    end = start + length
    if end > len(frame):
        raise DecodeError("SBE text runs past the end of the frame")
    return frame[start:end].decode(), end


def _levels(frame: bytes, offset: int) -> tuple[list[list[str]], int]:
    size, count = _GROUP.unpack_from(frame, offset)
    offset += _GROUP.size
    if size < _LEVEL.size or offset + size * count > len(frame):
        raise DecodeError("SBE level group runs past the end of the frame")
    levels = []
    for _ in range(count):
        price, quantity = _LEVEL.unpack_from(frame, offset)
        levels.append([_PRICES[price], _quantity(quantity)])
        offset += size
    return levels, offset


def decode(frame: bytes) -> dict | None:
    """The JSON-shaped message of an order book frame; None for any other
    template (fills, orders, tickers, ...), which the caller may handle."""
    try:
        block, template, schema, version = _HEADER.unpack_from(frame)
        if schema != 1 or version != 1:
            raise DecodeError(f"unexpected SBE schema {schema} version {version}")
        if template not in (SNAPSHOT, DELTA, OWNER_DELTA):
            return None
        body = _HEADER.size
        sid, seq, sending_ts_ms, _request_id, clock = _DELIVERY.unpack_from(frame, body)
        fields = body + _DELIVERY.size
        after = body + block
        if block < _BLOCKS[template] or after > len(frame):
            raise DecodeError("SBE block is short or runs past the end of the frame")
        if template == SNAPSHOT:
            present, market_id = _SNAPSHOT.unpack_from(frame, fields)
            yes, after = _levels(frame, after)
            no, after = _levels(frame, after)
            ticker, _ = _text(frame, after)
            payload: dict = {
                "market_ticker": ticker,
                "market_id": _uuid(market_id) if present else "",
                "clock": clock,
            }
            # The JSON feed leaves out a side with no levels.
            if yes:
                payload["yes_dollars_fp"] = yes
            if no:
                payload["no_dollars_fp"] = no
            kind = "orderbook_snapshot"
        else:
            market_id, price, delta, side, updated = _DELTA.unpack_from(frame, fields)
            ticker, after_ticker = _text(frame, after)
            payload = {
                "market_ticker": ticker,
                "market_id": _uuid(market_id),
                "clock": clock,
                "price_dollars": _PRICES[price],
                "delta_fp": _quantity(delta),
                "side": _SIDES[side],
            }
            if updated != _NULL_INT64:
                payload["ts_ms"] = updated
            if template == OWNER_DELTA:
                (subaccount,) = _SUBACCOUNT.unpack_from(frame, fields + _DELTA.size)
                client_order_id, _ = _text(frame, after_ticker)
                if client_order_id:
                    payload["client_order_id"] = client_order_id
                if subaccount != _NULL_INT64:
                    payload["subaccount"] = subaccount
            kind = "orderbook_delta"
        message = {"type": kind, "sid": sid, "msg": payload}
        if seq:
            message["seq"] = seq
        message["sending_ts_ms"] = sending_ts_ms
        return message
    except (struct.error, IndexError, KeyError, UnicodeDecodeError) as error:
        raise DecodeError(f"malformed SBE frame: {error}") from error
