"""Wait For Response checks that the Playwright and Selenium journeys share.

Each check takes an Optics SDK whose page is the shop's network page. A script fires its request
without waiting for it, so the same script works on either driver.
"""
import json
import threading
import traceback
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from optics_framework.common.error import Code, OpticsError

invalid_waits = pytest.mark.parametrize("url,path,condition,code", [
    ("  ", "$", None, Code.E0403),
    ("/api/fail", "$.", None, Code.E0403),
    ("/api/fail", "$", "$ ==", Code.E0403),
    ("/api/fail", "$", "unknown > 0", Code.E0403),
    ("/api/fail", "$", "len()", Code.E0403),
    ("/api/fail", "$", "$.upper()", Code.E0406),
])

decoded_sizes = pytest.mark.parametrize("route,expected", [
    ("/api/gzip-json", {"n": 1}),
    ("/api/chunked-json", {"n": 1}),
    ("/api/no-length", "small"),
])


def check_root_body_check_distinguishes_json_null_from_an_omitted_body(sdk):
    sdk.execute_script("fetch('/api/null')")
    captured = sdk.wait_for_response("/api/null", path="$")
    assert captured["body"] is None
    assert "reason" not in captured

    sdk.execute_script("fetch('/api/null')")
    assert sdk.wait_for_response("/api/null", path="$", condition="$ == null")["body"] is None

    sdk.execute_script("fetch('/api/compressed')")
    with pytest.raises(OpticsError, match="too large") as caught:
        sdk.wait_for_response("/api/compressed", path="$")
    assert caught.value.code == Code.E0401


def _assert_private_error(error, code, secret):
    assert error.code == code
    assert secret not in str(error)
    assert secret not in "".join(traceback.format_exception(error))
    for chained in (error.__cause__, error.__context__):
        if chained is not None:
            assert secret not in str(chained)


def check_invalid_jsonpath_keeps_the_registered_operator_private(sdk, search_field):
    secret = "privateOperator"
    sdk.enter_text(search_field, "@:" + secret)
    sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as caught:
        sdk.wait_for_response("/api/fail", path=f"`{secret}`")
    _assert_private_error(caught.value, Code.E0403, secret)


def check_failed_conversion_keeps_the_matched_value_private(sdk, search_field):
    secret = "boom"
    sdk.enter_text(search_field, "@:" + secret)
    sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as caught:
        sdk.wait_for_response("/api/fail", path="$.error", condition="int($) > 0")
    _assert_private_error(caught.value, Code.E0403, secret)

    sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as refused:
        sdk.wait_for_response("/api/fail", path="$.error", condition="$.upper()")
    _assert_private_error(refused.value, Code.E0406, secret)


def check_invalid_wait_leaves_matching_response_available(sdk, url, path, condition, code):
    sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as caught:
        sdk.wait_for_response(url, path=path, condition=condition)
    assert caught.value.code == code
    assert sdk.wait_for_response("/api/fail", path="$.error")["body"] == {"error": "boom"}


def check_binary_media_type_ignores_filename_parameter(sdk):
    sdk.execute_script("fetch('/api/binary')")
    assert sdk.wait_for_response("/api/binary")["reason"] == "binary"


def check_decoded_size_controls_response_capture(sdk, route, expected):
    sdk.execute_script(f"fetch('{route}').then(r => r.arrayBuffer()).then(() => true)")
    response = sdk.wait_for_response(route)
    assert response["status"] == 200
    assert response.get("reason", response["body"]) == expected


def check_a_mock_answers_a_request_until_the_mocks_are_cleared(sdk):
    sdk.mock_response("**/api/*", "200", "late")
    sdk.mock_response("/api/orders", "503", '{"error": "down"}')
    sdk.mock_response("/api/orders", "503", '{"error": "newest"}')
    sdk.launch_app(sdk.execute_script("return location.href"))
    sdk.execute_script("fetch('/api/orders')")
    mocked = sdk.wait_for_response("/api/orders")
    assert (mocked["status"], mocked["body"]) == (503, {"error": "newest"})
    sdk.execute_script("fetch('/api/fail')")
    by_glob = sdk.wait_for_response("/api/fail")
    assert (by_glob["status"], by_glob["body"]) == (200, "late")

    # Cross-origin JSON POST sends a CORS preflight OPTIONS request that the fixture server refuses with 501.
    other_origin = sdk.execute_script("return location.origin.replace('127.0.0.1', 'localhost')")
    sdk.mock_response("**/api/cross", "201", '{"ok": true}')
    cross = sdk.execute_script(
        f"return fetch('{other_origin}/api/cross', "
        "{method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'})"
        ".then(async r => [r.status, await r.json()])"
    )
    assert cross == [201, {"ok": True}]

    sdk.clear_mocks()
    sdk.execute_script("fetch('/api/orders')")
    served = sdk.wait_for_response("/api/orders")
    assert (served["status"], served["body"]["items"]) == (200, ["tea", "milk", "rice"])


@contextmanager
def order_feed() -> Iterator[str]:
    """A WebSocket that greets the page, then answers each order it sends with two updates and a binary receipt.

    It answers "long" with a message past the size limit, and "flood" with 250 messages, more than the 200 a run keeps.
    """
    from websockets.sync.server import serve

    answers = {"long": ["x" * 1_000_001], "flood": [json.dumps({"n": number}) for number in range(1, 251)]}

    def talk(socket):
        socket.send("hello")
        for order in socket:
            updates = [json.dumps({"kind": kind, "order": order}) for kind in ("accepted", "filled")]
            for answer in answers.get(order, [*updates, b"receipt"]):
                socket.send(answer)

    with serve(talk, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"ws://127.0.0.1:{server.socket.getsockname()[1]}/feed"


def open_feed(sdk, feed):
    """Put a button on the page that sends an order over its socket, once the greeting is in.

    The script ends in null: Playwright would call a script whose value is a function.
    """
    sdk.execute_script(
        f"const s = new WebSocket('{feed}');"
        "s.onmessage = () => { s.onmessage = null; const b = document.createElement('button');"
        " b.textContent = 'Place order'; let n = 6; b.onclick = () => s.send(String(++n)); document.body.append(b); }; null"
    )
    sdk.validate_element("Place order", timeout="5")


def check_messages_after_a_press_are_claimed_one_at_a_time(sdk, feed):
    open_feed(sdk, feed)
    sdk.press_element("Place order")
    # The greeting came before the press, so the first claim is the order's own first update.
    first = sdk.wait_for_response("/feed", method="websocket", path="$.kind", condition="$ == 'accepted'")
    assert first == {"url": feed, "data": {"kind": "accepted", "order": "7"}}
    assert sdk.wait_for_response("ws://**/feed", method="WEBSOCKET")["data"]["kind"] == "filled"
    assert sdk.wait_for_response("/feed", method="WEBSOCKET") == {"url": feed, "data": None, "reason": "binary"}

    sdk.press_element("Place order")
    assert sdk.wait_for_response("/feed", method="WEBSOCKET", path="$.order", condition="$ == '8'")["data"]["kind"] == "accepted"


def check_a_busy_socket_keeps_its_newest_messages_and_every_response(sdk, feed):
    sdk.execute_script(
        "fetch('/api/orders').then(r => r.text()).then(() => {"
        f" const s = new WebSocket('{feed}'); s.onopen = () => s.send('flood');"
        " let seen = 0; s.onmessage = () => { if (++seen < 251) return;"
        " const p = document.createElement('p'); p.textContent = 'Flood is in'; document.body.append(p); }; });"
    )
    sdk.validate_element("Flood is in", timeout="10")
    # The greeting and the first 50 went to make room; the response did not.
    assert sdk.wait_for_response("/feed", method="WEBSOCKET")["data"] == {"n": 51}
    assert sdk.wait_for_response("/api/orders")["status"] == 200


def check_a_message_past_the_size_limit_says_why_it_is_not_kept(sdk, feed):
    sdk.execute_script(f"const s = new WebSocket('{feed}'); s.onmessage = () => {{ s.onmessage = null; s.send('long'); }}; null")
    assert sdk.wait_for_response("/feed", method="WEBSOCKET")["data"] == "hello"
    assert sdk.wait_for_response("/feed", method="WEBSOCKET") == {"url": feed, "data": None, "reason": "too large"}


def check_a_wait_that_misses_messages_says_how_to_claim_them(sdk, feed):
    open_feed(sdk, feed)
    sdk.press_element("Place order")
    sdk.wait_for_response("/feed", method="WEBSOCKET")
    with pytest.raises(OpticsError, match="add method=WEBSOCKET") as plain:
        sdk.wait_for_response("/feed", timeout="1")
    assert plain.value.code == Code.E0401
    with pytest.raises(OpticsError, match="No message to '/other' came within 1s") as other:
        sdk.wait_for_response("/other", method="WEBSOCKET", timeout="1")
    assert f"message {feed}" in str(other.value)
    with pytest.raises(OpticsError, match="has a status") as refused:
        sdk.wait_for_response("/feed", method="WEBSOCKET", status="200")
    assert refused.value.code == Code.E0403
