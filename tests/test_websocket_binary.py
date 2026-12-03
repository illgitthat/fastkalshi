import asyncio
import importlib
import json

import pytest

from fastkalshi.websocket import sbe
from tests.test_websocket import FakeConnection, FakeWebSocket, RecordingClient

# The same two events as Kalshi sent them on a binary and on a JSON connection
# (production, 2026-12-03).
SNAPSHOT_FRAME = bytes.fromhex(
    "39000100010001000100000000000000f60000000000000047315a3ba201000000000000"
    "00000000a14e6c2c070000000101a23a1519da7808a1bce713391845670a000100000064"
    "0021c90200000000000a00120000006400988c030000000000c800f0370500000000002c"
    "01288e030000000000dc05202c0e0000000000400650aa000000000000901a1098020000"
    "000000bc1ba861000000000000141ebc2e010000000000781e3466010000000000401f78"
    "370000000000006c2040fa010000000000342110ef00000000000060221c250000000000"
    "00282308070000000000008c23d83a010000000000b824ecee0100000000001c25e50c00"
    "000000000080259d860000000000001f0000004b584e42415350524541442d3236444543"
    "3033434c454348492d4348493234"
)
SNAPSHOT_JSON = (
    '{"type":"orderbook_snapshot","sid":1,"seq":303,"msg":{"market_ticker":'
    '"KXNBASPREAD-26DEC03CLECHI-CHI24","market_id":'
    '"01a23a15-19da-7808-a1bc-e71339184567","clock":30810066593,'
    '"yes_dollars_fp":[["0.0100","1825.61"]],"no_dollars_fp":[["0.0100","2326.00"],'
    '["0.0200","3420.00"],["0.0300","2330.00"],["0.1500","9288.00"],'
    '["0.1600","436.00"],["0.6800","1700.00"],["0.7100","250.00"],'
    '["0.7700","775.00"],["0.7800","917.00"],["0.8000","142.00"],'
    '["0.8300","1296.00"],["0.8500","612.00"],["0.8800","95.00"],'
    '["0.9000","18.00"],["0.9100","806.00"],["0.9400","1267.00"],'
    '["0.9500","33.01"],["0.9600","344.61"]]},"sending_ts_ms":1796292096377}'
)
DELTA_FRAME = bytes.fromhex(
    "4b000200010001000100000000000000a70000000000000047315a3ba201000000000000"
    "00000000a98a6d2c0700000001a237fed39875029c35ea4e35e3c4fb540b08eeffffffff"
    "ffff022f315a3ba20100001d0000004b58495446574d415443482d323644454330335055"
    "53455a5a2d455a5a"
)
DELTA_JSON = (
    '{"type":"orderbook_delta","sid":1,"seq":104,"msg":{"market_ticker":'
    '"KXITFWMATCH-26DEC03PUSEZZ-EZZ","market_id":'
    '"01a237fe-d398-7502-9c35-ea4e35e3c4fb","clock":30810147497,'
    '"price_dollars":"0.2900","delta_fp":"-46.00","side":"no",'
    '"ts":"2026-12-03T10:01:36.303Z","ts_ms":1796292096303},'
    '"sending_ts_ms":1796292096340}'
)


def event(message: dict) -> dict:
    """What an order book handler reads: sid, seq and send time belong to the
    connection, and only JSON repeats ts_ms as an RFC 3339 string."""
    payload = {key: value for key, value in message["msg"].items() if key != "ts"}
    return {"type": message["type"], "msg": payload}


@pytest.mark.parametrize(
    ("frame", "text"),
    [(SNAPSHOT_FRAME, SNAPSHOT_JSON), (DELTA_FRAME, DELTA_JSON)],
)
def test_order_book_frame_decodes_to_the_json_message(frame, text):
    decoded = sbe.decode(frame)

    assert event(decoded) == event(json.loads(text))
    assert decoded["sid"] > 0 and decoded["seq"] > 0


def test_other_templates_are_left_to_the_caller():
    trade = bytearray(DELTA_FRAME)
    trade[2:4] = (4).to_bytes(2, "little")

    assert sbe.decode(bytes(trade)) is None


@pytest.mark.parametrize("cut", [4, 40, len(DELTA_FRAME) - 5])
def test_truncated_frame_is_a_decode_error(cut):
    with pytest.raises(sbe.DecodeError):
        sbe.decode(DELTA_FRAME[:cut])


def test_block_shorter_than_the_template_is_a_decode_error():
    short = bytearray(DELTA_FRAME)
    short[0:2] = (0).to_bytes(2, "little")

    with pytest.raises(sbe.DecodeError):
        sbe.decode(bytes(short))


def connect_with(monkeypatch, websocket, **attributes):
    module = importlib.import_module("fastkalshi.websocket.client")
    calls = []

    def connect(*args, **kwargs):
        calls.append(kwargs)
        return FakeConnection(websocket)

    monkeypatch.setattr(module, "request_headers", lambda method, url: {})
    monkeypatch.setattr(module.websockets, "connect", connect)
    client = RecordingClient()
    for name, value in attributes.items():
        setattr(client, name, value)
    asyncio.run(client.connect())
    return client, calls[0]


def test_binary_connection_delivers_order_book_frames_like_json(monkeypatch):
    snapshot = bytearray(SNAPSHOT_FRAME)
    snapshot[16:24] = (1).to_bytes(8, "little")  # seq 1, then the delta as seq 2
    # A delta of the snapshot's own market: re-encode the ticker and market id.
    ticker = b"KXNBASPREAD-26DEC03CLECHI-CHI24"
    delta = (
        bytearray(DELTA_FRAME[: 8 + 75]) + len(ticker).to_bytes(4, "little") + ticker
    )
    delta[16:24] = (2).to_bytes(8, "little")
    websocket = FakeWebSocket(incoming=[bytes(snapshot), bytes(delta)])
    websocket.subprotocol = sbe.SUBPROTOCOL

    client, kwargs = connect_with(monkeypatch, websocket, binary=True)

    assert kwargs["subprotocols"] == [sbe.SUBPROTOCOL]
    assert client.binary_negotiated
    assert [message["type"] for message in client.messages] == [
        "orderbook_snapshot",
        "orderbook_delta",
    ]
    assert client.messages[1]["msg"]["price_dollars"] == "0.2900"
    assert client.messages[1]["msg"]["delta_fp"] == "-46.00"


def test_malformed_binary_frame_closes_the_connection(monkeypatch):
    websocket = FakeWebSocket(incoming=[DELTA_FRAME[:30]])

    client, _kwargs = connect_with(monkeypatch, websocket, binary=True)

    assert websocket.closed == (1002, "Invalid binary frame")
    assert client.messages == []


def test_connection_defaults_stay_json_and_uncompressed(monkeypatch):
    client, kwargs = connect_with(monkeypatch, FakeWebSocket())

    assert (kwargs["compression"], kwargs["subprotocols"]) == (None, None)
    assert not client.binary_negotiated


def test_compression_setting_reaches_the_connection(monkeypatch):
    _client, kwargs = connect_with(monkeypatch, FakeWebSocket(), compression="deflate")

    assert kwargs["compression"] == "deflate"
