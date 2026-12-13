"""Unit tests against a fake server (httpx.MockTransport): no key, no network, no cost."""

import asyncio
import json

import httpx
import pytest

import crawl4ai_cloud._client as client_module
from crawl4ai_cloud import (
    AsyncCrawl4AI,
    AuthenticationError,
    BadRequestError,
    BlockedError,
    Crawl4AI,
    NotFoundError,
    PaymentRequiredError,
    RateLimitError,
    ServerError,
)

PAGE = {"ok": True, "markdown": "# Hi", "engine": "archive", "ms": 4, "text_len": 2, "new_field": 1}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Retries and polling do not wait in tests; the waits are recorded instead."""
    waits = []
    monkeypatch.setattr(client_module.time, "sleep", waits.append)
    return waits


@pytest.fixture(autouse=True)
def no_env_key(monkeypatch):
    monkeypatch.delenv("CRAWL4AI_API_KEY", raising=False)
    monkeypatch.delenv("CRAWL4AI_KEY", raising=False)


def fake(*answers):
    """Returns (client, requests): the client gets `answers` in order, one per request;
    `requests` records what it sent."""
    requests = []
    queue = list(answers)

    def handler(request):
        requests.append(request)
        return queue.pop(0)

    client = Crawl4AI("sk_test", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    return client, requests


def ndjson(*lines):
    return httpx.Response(200, content="\n".join(json.dumps(l) for l in lines) + "\n")


def test_key_from_env_and_missing(monkeypatch):
    with pytest.raises(AuthenticationError):
        Crawl4AI().scrape("https://example.com")  # no transport: raising here means nothing was sent
    monkeypatch.setenv("CRAWL4AI_KEY", "sk_old_name")
    assert Crawl4AI()._headers["Authorization"] == "Bearer sk_old_name"
    monkeypatch.setenv("CRAWL4AI_API_KEY", "sk_new_name")
    assert Crawl4AI()._headers["Authorization"] == "Bearer sk_new_name"


@pytest.mark.parametrize("key", ["sk_live_SEC\nRET", "sk_live_SECRÉT", "sk live"])
def test_key_with_a_bad_character_raises_without_the_key(key):
    with pytest.raises(AuthenticationError) as caught:
        Crawl4AI(key)
    assert "SEC" not in str(caught.value)


def test_spaces_around_the_key_are_dropped():
    assert Crawl4AI("sk_test\n")._headers["Authorization"] == "Bearer sk_test"


def test_scrape_sends_only_set_fields_and_reads_result():
    client, requests = fake(httpx.Response(200, json=PAGE, headers={"x-c4-cost": "0.500", "x-c4-balance": "99.5"}))
    page = client.scrape("https://example.com", format="md", parse={"links": True})

    sent = requests[0]
    assert sent.method == "POST" and sent.url == "https://api.crawl4ai.com/scrape"
    assert sent.headers["authorization"] == "Bearer sk_test"
    assert json.loads(sent.content) == {"url": "https://example.com", "format": "md", "parse": {"links": True}}
    assert page.ok and page.markdown == "# Hi" and page.engine == "archive" and page.html is None
    assert page.cost == 0.5 and page.balance == 99.5 and page.allowance_left is None
    assert page.raw["new_field"] == 1  # a field the SDK does not know is kept


@pytest.mark.parametrize(
    "answer, error_class, code",
    [
        (httpx.Response(402, json={"error": "no_credit", "message": "Out of credits", "actions": {"subscribe": "u"}}),
         PaymentRequiredError, "no_credit"),
        (httpx.Response(403, json={"ok": False, "reason": "login-wall"}), BlockedError, "login-wall"),
        (httpx.Response(401), AuthenticationError, None),
        (httpx.Response(422, text="missing field `url`"), BadRequestError, None),
        (httpx.Response(502, json={"ok": False, "reason": "no-answer"}), ServerError, "no-answer"),
    ],
)
def test_error_answers_become_exceptions(answer, error_class, code):
    client, requests = fake(answer)
    with pytest.raises(error_class) as caught:
        client.scrape("https://example.com")
    assert caught.value.status == answer.status_code and caught.value.code == code
    assert caught.value.message
    assert len(requests) == 1  # none of these is retried


def test_payment_error_keeps_message_and_actions():
    client, _ = fake(httpx.Response(402, json={"error": "no_credit", "message": "Out of credits", "actions": {"subscribe": "u"}}))
    with pytest.raises(PaymentRequiredError) as caught:
        client.search("x")
    assert str(caught.value) == "Out of credits" and caught.value.actions == {"subscribe": "u"}


def test_busy_is_retried_with_retry_after(no_sleep):
    client, requests = fake(
        httpx.Response(503, json={"ok": False, "reason": "busy"}, headers={"retry-after": "3"}),
        httpx.Response(200, json=PAGE),
    )
    assert client.scrape("https://example.com").ok
    assert len(requests) == 2 and no_sleep == [3.0]


def test_retries_stop_after_max_retries():
    client, requests = fake(*[httpx.Response(429, json={"error": "rate_limited"})] * 4)
    with pytest.raises(RateLimitError):
        client.search("x")
    assert len(requests) == 4  # the first try and 3 retries


def test_500_is_retried_for_search_but_not_for_starting_a_job():
    client, requests = fake(httpx.Response(500), httpx.Response(200, json={"results": []}))
    assert client.search("x").results == []
    assert len(requests) == 2

    client, requests = fake(httpx.Response(500), httpx.Response(200, json={"job_id": "j_1"}))
    with pytest.raises(ServerError):
        client.start_scrape_job(["https://example.com"])
    assert len(requests) == 1


def test_scrape_batch_yields_items_and_skips_the_summary():
    client, _ = fake(ndjson(
        {"url": "https://a.com", "ok": True, "result": PAGE, "cost": "0.500", "effort": 1},
        {"url": "https://b.com", "ok": False, "error": "upstream status 502"},
        {"summary": {"cost": "0.500", "priced": 1, "urls": 2}},
    ))
    items = list(client.scrape_batch(["https://a.com", "https://b.com"]))
    assert [i.url for i in items] == ["https://a.com", "https://b.com"]
    assert items[0].result.markdown == "# Hi" and items[0].cost == 0.5
    assert not items[1].ok and items[1].error == "upstream status 502" and items[1].result is None


def test_job_wait_and_results_read_every_page(no_sleep):
    client, requests = fake(
        httpx.Response(200, json={"job_id": "j_1", "status": "pending"}),
        httpx.Response(200, json={"job_id": "j_1", "status": "running", "counts": {"pending": 1}}),
        httpx.Response(200, json={"job_id": "j_1", "status": "done", "counts": {"done": 1, "error": 1}}),
        ndjson({"url": "https://a.com", "ok": True, "markdown": "# A", "seq": 0},
               {"url": "https://b.com", "ok": False, "error": {"class": "transient_exhausted", "detail": "http 502"}, "seq": 1}),
        httpx.Response(200, content=b""),
    )
    job = client.wait_scrape_job("j_1", poll_interval=1.5)
    assert job.status == "done" and job.counts == {"done": 1, "error": 1}
    assert no_sleep == [1.5, 1.5]

    items = list(client.get_scrape_job_results("j_1"))
    assert [i.url for i in items] == ["https://a.com", "https://b.com"]
    assert items[1].error["class"] == "transient_exhausted"
    assert [r.url.params.get("after") for r in requests[3:]] == ["0", "2"]


def test_wait_times_out(monkeypatch):
    clock = iter([0.0, 5.0, 11.0])
    monkeypatch.setattr(client_module.time, "monotonic", lambda: next(clock))
    client, _ = fake(*[httpx.Response(200, json={"status": "running"})] * 2)
    with pytest.raises(client_module.APITimeoutError):
        client.wait_scrape_job("j_1", timeout=10)


def test_wait_never_sleeps_past_its_timeout(monkeypatch, no_sleep):
    clock = iter([0.0, 9.0, 10.0])
    monkeypatch.setattr(client_module.time, "monotonic", lambda: next(clock))
    client, _ = fake(*[httpx.Response(200, json={"status": "running"})] * 2)
    with pytest.raises(client_module.APITimeoutError):
        client.wait_scrape_job("j_1", poll_interval=5, timeout=10)
    assert no_sleep == [1.0]  # 1 s left, not the full 5 s


def test_search_sends_deep_as_1_and_reads_markdown_and_deep_pages():
    client, requests = fake(httpx.Response(200, json={
        "results": [{"url": "https://a.com", "markdown": "# A"}, {"url": "https://b.com"}],
        "deep": {"launched": 2, "got": 1, "from_archive": 0, "late": 1, "ms": 900},
        "usage": {"deep_pages": 1},
    }))
    result = client.search("x", deep=True)
    assert requests[0].url.params["deep"] == "1" and "rich" not in requests[0].url.params
    assert [r.markdown for r in result.results] == ["# A", None]
    assert result.deep["got"] == 1 and result.usage == {"deep_pages": 1}


def test_answer_sends_schema_as_json_text_and_deep_as_0():
    client, requests = fake(httpx.Response(200, json={
        "answered": True, "answer": {"text": '{"city":"Paris"}', "source": "crawl4ai", "sources": [{"title": "T", "url": "u"}]},
    }))
    result = client.answer("capital of France?", schema={"type": "object"}, deep=False)
    params = requests[0].url.params
    assert params["schema"] == '{"type":"object"}' and params["deep"] == "0" and params["q"] == "capital of France?"
    assert json.loads(result.answer.text) == {"city": "Paris"} and result.answer.sources[0].url == "u"


def test_serp_reads_nested_results():
    client, requests = fake(httpx.Response(200, json={
        "results": [{"position": 1, "domain": "example.com", "sitelinks": [{"title": "Docs", "url": "u"}]}],
        "blocks": ["organic"], "knowledge_panel": {"title": "X"},
    }))
    result = client.serp("crm", num=20, fresh=True)
    assert requests[0].url.params["num"] == "20" and requests[0].url.params["fresh"] == "1"
    assert result.results[0].sitelinks[0].title == "Docs" and result.raw["knowledge_panel"] == {"title": "X"}


def test_job_id_is_escaped_in_the_path():
    client, requests = fake(httpx.Response(200, json={"status": "done"}))
    client.get_scrape_job("a/b")
    assert requests[0].url.raw_path == b"/scrape/jobs/a%2Fb"


@pytest.mark.parametrize("job_id", ["", ".", ".."])
def test_job_id_that_is_a_folder_step_is_refused(job_id):
    client, requests = fake()
    with pytest.raises(ValueError):
        client.get_scrape_job(job_id)
    assert requests == []  # `..` would have sent the call to /scrape


def test_bypass_cache_is_sent():
    client, requests = fake(httpx.Response(200, json=PAGE))
    client.scrape("https://example.com", bypass_cache=True)
    assert json.loads(requests[0].content) == {"url": "https://example.com", "bypass_cache": True}


def test_timeout_holds_for_a_client_passed_in():
    requests = []
    transport = httpx.MockTransport(lambda request: requests.append(request) or httpx.Response(200, json=PAGE))
    Crawl4AI("sk_test", timeout=60, http_client=httpx.Client(transport=transport)).scrape("https://example.com")
    assert requests[0].extensions["timeout"]["read"] == 60  # not httpx's default of 5 s


def test_retry_reads_usage():
    client, _ = fake(httpx.Response(200, json={"job_id": "j_1", "retrying": 2, "usage": {"units": 2}}))
    result = client.retry_scrape_job("j_1")
    assert result.retrying == 2 and result.usage == {"units": 2}


def test_timeout_in_the_middle_of_a_stream_is_a_timeout():
    class StopsAfterOneLine(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"url": "https://a.com", "ok": true}\n'
            raise httpx.ReadTimeout("no more bytes")

    client, _ = fake(httpx.Response(200, stream=StopsAfterOneLine()))
    items = client.scrape_batch(["https://a.com", "https://b.com"])
    assert next(items).url == "https://a.com"
    with pytest.raises(client_module.APITimeoutError):
        next(items)


def test_line_separator_inside_a_page_does_not_split_the_stream():
    # U+2028 is valid unescaped in JSON text, and real pages hold it; httpx's iter_lines splits there.
    body = json.dumps({"url": "https://a.com", "ok": True, "result": {"markdown": "a\u2028b"}}, ensure_ascii=False) + "\n"
    client, _ = fake(httpx.Response(200, content=body.encode()))
    assert [i.result.markdown for i in client.scrape_batch(["https://a.com"])] == ["a\u2028b"]

    async def run():
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body.encode()))
        async with AsyncCrawl4AI("sk_test", http_client=httpx.AsyncClient(transport=transport)) as client:
            return [i.result.markdown async for i in client.scrape_batch(["https://a.com"])]

    assert asyncio.run(run()) == ["a\u2028b"]


def test_200_cut_off_midway_is_not_sent_again():
    class CutOff(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"ok": true, "mark'
            raise httpx.ReadError("connection reset")

    client, requests = fake(httpx.Response(200, stream=CutOff()), httpx.Response(200, json=PAGE))
    with pytest.raises(client_module.APIConnectionError):
        client.scrape("https://example.com")
    assert len(requests) == 1  # the 200 shows the page already ran and was paid for


def test_answer_that_is_not_json_is_a_connection_error():
    client, _ = fake(httpx.Response(200, text="<html>proxy login</html>"), httpx.Response(200, text="<html>\n"))
    with pytest.raises(client_module.APIConnectionError, match="not JSON: <html>proxy login"):
        client.search("x")
    with pytest.raises(client_module.APIConnectionError, match="not JSON"):
        list(client.scrape_batch(["https://a.com"]))


def test_async_client_retries_and_streams(monkeypatch):
    waits = []

    async def record_wait(seconds):
        waits.append(seconds)

    monkeypatch.setattr(client_module.asyncio, "sleep", record_wait)
    answers = [
        httpx.Response(503, json={"reason": "busy"}, headers={"retry-after": "2"}),
        httpx.Response(200, json=PAGE),
        ndjson({"url": "https://a.com", "ok": True, "result": PAGE}, {"summary": {"urls": 1}}),
    ]

    async def run():
        transport = httpx.MockTransport(lambda request: answers.pop(0))
        async with AsyncCrawl4AI("sk_test", http_client=httpx.AsyncClient(transport=transport)) as client:
            page = await client.scrape("https://example.com")
            items = [i async for i in client.scrape_batch(["https://a.com"])]
        return page, items

    page, items = asyncio.run(run())
    assert page.markdown == "# Hi" and [i.url for i in items] == ["https://a.com"] and waits == [2.0]


def test_tools_find_sends_the_filters_and_reads_the_page():
    client, requests = fake(httpx.Response(200, json={
        "tools": [{"id": "amazon-product", "name": ["Amazon", "product"], "cost": "1 cr", "status": "verified"}],
        "total": 3, "next_cursor": "2",
    }))
    page = client.tools.find("amazon product", kind="sites", essential=True, limit=2)
    assert requests[0].url.path == "/tools"
    assert dict(requests[0].url.params) == {"q": "amazon product", "kind": "sites", "essential": "true", "limit": "2"}
    assert page.tools[0].id == "amazon-product" and page.tools[0].cost == "1 cr" and page.next_cursor == "2"


def test_tools_get_and_estimate_read_the_tool():
    client, requests = fake(
        httpx.Response(200, json={"id": "scrape", "inputs": [{"name": "url", "required": True}], "input_schema": {}}),
        httpx.Response(200, json={"tool": "amazon-product", "data": {"text": "1 cr", "rule": "1 credit a run"}}),
    )
    assert client.tools.get("scrape").inputs[0]["name"] == "url"
    assert client.tools.estimate("amazon-product", {"product": "B0"}).data == {"text": "1 cr", "rule": "1 credit a run"}
    assert requests[1].method == "POST" and requests[1].url.path == "/tools/amazon-product/estimate"
    assert json.loads(requests[1].content) == {"product": "B0"}


def test_tools_run_posts_the_inputs_and_fresh_and_reads_rows():
    client, requests = fake(httpx.Response(
        200, headers={"x-c4-cost": "1.000"},
        json={"tool": "amazon-product", "request_id": "req_1", "took_ms": 9, "usage": {"credits": 1}, "rows": [{"asin": "B0"}]},
    ))
    run = client.tools.run("amazon-product", {"product": "B0", "fresh": "an input, not the option"}, fresh=True)
    assert json.loads(requests[0].content) == {"product": "B0", "fresh": "an input, not the option"}
    assert requests[0].headers["crawl4ai-fresh"] == "true"
    assert run.rows == [{"asin": "B0"}] and run.request_id == "req_1" and run.cost == 1.0


def test_tools_errors_keep_details_and_did_you_mean():
    client, _ = fake(
        httpx.Response(422, json={"error": "invalid_input", "details": [{"problem": "url is required"}], "tool": "scrape"}),
        httpx.Response(404, json={"error": "tool_not_found", "did_you_mean": ["amazon-product"]}),
    )
    with pytest.raises(BadRequestError) as e:
        client.tools.run("scrape", {})
    assert e.value.code == "invalid_input" and e.value.message == "invalid_input: url is required"
    with pytest.raises(NotFoundError) as e:
        client.tools.get("amazon-produc")
    assert e.value.body["did_you_mean"] == ["amazon-product"]


def test_tools_run_is_not_sent_again_after_a_500_and_tool_failing_is_not_retried(no_sleep):
    client, requests = fake(httpx.Response(500), httpx.Response(503, json={"error": "tool_failing"}))
    with pytest.raises(ServerError):
        client.tools.run("amazon-product", {"product": "B0"})
    with pytest.raises(ServerError) as e:
        client.tools.find("amazon")
    assert len(requests) == 2 and e.value.code == "tool_failing" and no_sleep == []


def test_tool_id_that_is_a_folder_step_is_refused():
    client, requests = fake()
    with pytest.raises(ValueError):
        client.tools.run("..", {})
    assert requests == []


def test_a_cost_header_that_is_not_a_number_does_not_fail_a_charged_call():
    client, _ = fake(httpx.Response(200, headers={"x-c4-cost": "abc", "x-c4-balance": ""}, json=PAGE))
    page = client.scrape("https://example.com")
    assert page.markdown == "# Hi" and page.cost is None and page.balance is None


def test_async_tools_find_run_and_batch():
    async def go():
        answers = [httpx.Response(200, json={"tools": [{"id": "scrape"}]}),
                   httpx.Response(200, json={"tool": "scrape", "data": {"markdown": "# Hi"}}),
                   httpx.Response(202, json={"tool": "scrape", "data": {"job_id": "j_1"}})]
        transport = httpx.MockTransport(lambda request: answers.pop(0))
        async with AsyncCrawl4AI("sk_test", http_client=httpx.AsyncClient(transport=transport)) as client:
            found = await client.tools.find("scrape")
            run = await client.tools.run(found.tools[0].id, {"url": "https://example.com"})
            job = await client.tools.batch("scrape", [{"url": "https://example.com"}])
            return run.data["markdown"], job.data["job_id"]
    assert asyncio.run(go()) == ("# Hi", "j_1")


def test_without_a_key_only_find_and_get_are_sent():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"tools": [], "id": "scrape"})

    client = Crawl4AI(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    client.tools.find("amazon")
    client.tools.get("scrape")
    assert [("authorization" in r.headers) for r in requests] == [False, False]
    for call in (lambda: client.tools.run("scrape", {}), lambda: client.tools.estimate("scrape", {})):
        with pytest.raises(AuthenticationError):
            call()
    assert len(requests) == 2


def test_tools_batch_posts_tool_and_inputs_and_is_not_sent_again_after_a_500():
    job = {"tool": "scrape", "request_id": "req_1", "data": {"job_id": "j_1", "status": "pending"}}
    client, requests = fake(httpx.Response(202, json=job))
    run = client.tools.batch("scrape", [{"url": "https://example.com"}])
    assert (requests[0].url.path, json.loads(requests[0].content)) == (
        "/tools/batch",
        {"tool": "scrape", "inputs": [{"url": "https://example.com"}]},
    )
    assert run.data["job_id"] == "j_1"
    client, requests = fake(httpx.Response(500), httpx.Response(202, json=job))
    with pytest.raises(ServerError):
        client.tools.batch("scrape", [{"url": "https://example.com"}])
    assert len(requests) == 1


def test_without_a_key_find_does_not_send_the_http_clients_own_credentials():
    seen = []

    def handler(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"tools": []})

    transport = httpx.MockTransport(handler)
    Crawl4AI(http_client=httpx.Client(headers={"Authorization": "Bearer other"}, transport=transport)).tools.find()
    Crawl4AI(http_client=httpx.Client(auth=("user", "pass"), transport=transport)).tools.find()
    assert seen == [None, None]


def test_tools_batch_sends_idempotency_key_and_preserves_it_on_429_and_503_retry(no_sleep):
    job = {"tool": "scrape", "request_id": "req_1", "data": {"job_id": "j_1", "status": "pending", "duplicate": True}}
    max_key = "a" * 128
    client, requests = fake(
        httpx.Response(429, json={"error": "rate_limited"}, headers={"retry-after": "2"}),
        httpx.Response(503, json={"error": "busy"}, headers={"retry-after": "1"}),
        httpx.Response(202, json=job),
        httpx.Response(202, json=job),
        httpx.Response(202, json=job),
    )
    run = client.tools.batch("scrape", [{"url": "https://example.com"}], idempotency_key="batch-key-1")
    assert [r.headers.get("idempotency-key") for r in requests[:3]] == ["batch-key-1"] * 3
    assert run.data["job_id"] == "j_1" and run.data["duplicate"] is True and no_sleep == [2.0, 1.0]

    client.tools.batch("scrape", [{"url": "https://example.com"}], idempotency_key=max_key)
    assert requests[3].headers.get("idempotency-key") == max_key

    client.tools.batch("scrape", [{"url": "https://example.com"}])
    assert "idempotency-key" not in requests[4].headers


def test_tools_batch_with_idempotency_key_never_retries_500_504_tool_failing_or_network_error(no_sleep):
    job = {"tool": "amazon-product", "request_id": "req_1", "data": {"job_id": "j_1"}}
    for response in (
        httpx.Response(500),
        httpx.Response(504, json={"error": "timeout"}),
        httpx.Response(503, json={"error": "tool_failing"}),
    ):
        client, requests = fake(response, httpx.Response(202, json=job))
        with pytest.raises(ServerError):
            client.tools.batch("amazon-product", [{"product": "B0"}], idempotency_key="batch-key-2")
        assert len(requests) == 1
    assert no_sleep == []

    dropped = []

    def drop(request):
        dropped.append(request)
        raise httpx.ConnectError("connection reset")

    client = Crawl4AI("sk_test", http_client=httpx.Client(transport=httpx.MockTransport(drop)))
    with pytest.raises(client_module.APIConnectionError):
        client.tools.batch("scrape", [{"url": "https://example.com"}], idempotency_key="batch-key-3")
    assert len(dropped) == 1


@pytest.mark.parametrize(
    ("bad_key", "expected_part"),
    [
        ("", "empty"),
        ("a" * 129, "128"),
        ("   ", "not allowed"),
        ("batch-key 1", "not allowed"),
        (" lead", "not allowed"),
        ("trail ", "not allowed"),
        ("a/b", "not allowed"),
        ("a\\b", "not allowed"),
        ("a?b", "not allowed"),
        ("a#b", "not allowed"),
        ("a%20b", "not allowed"),
        ("bad\r\nX-Inject: 1", "not allowed"),
        ("\r\n", "not allowed"),
        ("bad\nkey", "not allowed"),
        ("bad\tkey", "not allowed"),
        ("clée", "not allowed"),
    ],
)
def test_tools_batch_refuses_invalid_idempotency_key_before_sending(bad_key, expected_part):
    client, requests = fake()
    with pytest.raises(ValueError) as caught:
        client.tools.batch("scrape", [{"url": "https://example.com"}], idempotency_key=bad_key)
    assert expected_part in str(caught.value)
    assert "Inject" not in str(caught.value)
    assert requests == []


def test_tools_batch_refuses_non_string_idempotency_key():
    client, requests = fake()
    with pytest.raises(TypeError, match="string"):
        client.tools.batch("scrape", [{"url": "https://example.com"}], idempotency_key=123)  # type: ignore[arg-type]
    assert requests == []


def test_async_tools_batch_sends_retries_and_validates_idempotency_key(monkeypatch):
    waited = []

    async def fake_sleep(seconds):
        waited.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def go():
        seen = []
        answers = [
            httpx.Response(429, json={"error": "rate_limited"}, headers={"retry-after": "1"}),
            httpx.Response(202, json={"tool": "scrape", "data": {"job_id": "j_1", "duplicate": True}}),
            httpx.Response(500),
        ]

        def handler(request):
            seen.append(request)
            return answers.pop(0)

        async with AsyncCrawl4AI("sk_test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))) as client:
            run = await client.tools.batch("scrape", [{"url": "https://example.com"}], idempotency_key="async-key-1")
            assert run.data["duplicate"] is True
            with pytest.raises(ServerError):
                await client.tools.batch("amazon-product", [{"product": "B0"}], idempotency_key="async-key-2")
            for bad in ("async-key 1", "a/b", "a" * 129, "bad\nkey"):
                with pytest.raises(ValueError):
                    await client.tools.batch("scrape", [{"url": "https://example.com"}], idempotency_key=bad)
        return seen

    seen = asyncio.run(go())
    assert [r.headers["idempotency-key"] for r in seen] == ["async-key-1", "async-key-1", "async-key-2"]
    assert waited == [1.0]
