import asyncio
from pathlib import Path

import pytest
import watch_nzta
from watch_nzta import (
    Config,
    ManualActionRequired,
    Slot,
    TransientNztaWarning,
    extract_nzta_page_warning,
    extract_target_dates,
    extract_time,
    format_debug_slots,
    format_slot_message,
    is_recoverable_nzta_page_warning,
    is_transient_nzta_page_warning,
    normalize_slots,
    normalize_nzta_date,
    parse_curl_defaults,
    parse_bool,
    rewrite_cdp_ws_url,
)


def test_parse_curl_defaults_ignores_pii_and_reads_availability() -> None:
    defaults = parse_curl_defaults(Path("cURL.txt"))
    assert defaults.api_key
    assert defaults.api_version == "1.0"
    assert defaults.class_code == "Class1F"
    assert defaults.test_type == 31
    assert defaults.date_from == "01/07/2026"
    assert defaults.date_to == "31/07/2026"
    assert defaults.location_id == "000107"
    assert defaults.site_id == "16900618"
    assert defaults.recaptcha_site_key


def test_rewrite_cdp_ws_url_uses_roxy_host_for_loopback() -> None:
    actual = rewrite_cdp_ws_url(
        "ws://127.0.0.1:52314/devtools/browser/abc",
        "http://10.244.226.217:50000",
        None,
    )
    assert actual == "ws://10.244.226.217:52314/devtools/browser/abc"


def test_extract_target_dates_supports_common_formats() -> None:
    data = {"dates": ["2026-07-05T00:00:00", "06/07/2026", "01/08/2026"]}
    assert extract_target_dates(data, "01/07/2026", "31/07/2026") == {"05/07/2026", "06/07/2026"}


def test_extract_time_from_iso_datetime_uses_hour_and_minute() -> None:
    assert extract_time("2026-08-11T09:00:00") == "09:00"
    assert extract_time("2026-08-11T15:00:00") == "15:00"


def test_normalize_nzta_date_accepts_slash_and_dash() -> None:
    assert normalize_nzta_date("31/03/1995") == "31/03/1995"
    assert normalize_nzta_date("31-03-1995") == "31/03/1995"
    assert parse_bool("true") is True
    assert parse_bool("false") is False


def test_extract_nzta_page_warning_detects_try_again_later() -> None:
    assert (
        extract_nzta_page_warning("Book a practical driver licence test\nWe're sorry, something went wrong. Please try again later.")
        == "We're sorry, something went wrong. Please try again later."
    )
    assert (
        extract_nzta_page_warning("Web page timeout\nSorry, the page timed out. You'll need to start again.")
        == "Web page timeout: Sorry, the page timed out. You'll need to start again."
    )
    assert extract_nzta_page_warning("normal page") is None


def test_is_recoverable_nzta_page_warning() -> None:
    assert is_recoverable_nzta_page_warning("Web page timeout: Sorry, the page timed out. You'll need to start again.")
    assert not is_recoverable_nzta_page_warning("We're sorry, something went wrong. Please try again later.")
    assert not is_recoverable_nzta_page_warning(None)


def test_is_transient_nzta_page_warning() -> None:
    assert is_transient_nzta_page_warning("We're sorry, something went wrong. Please try again later.")
    assert not is_transient_nzta_page_warning("Web page timeout: Sorry, the page timed out. You'll need to start again.")
    assert not is_transient_nzta_page_warning(None)


def test_normalize_slots_dedup_input_shape() -> None:
    config = minimal_config()
    data = {
        "slots": [
            {"slotDate": "2026-07-08T00:00:00", "startTime": "09:30", "slotId": "a"},
            {"slotDate": "09/07/2026", "available": True},
            {"slotDate": "10/07/2026", "available": False},
        ]
    }
    slots = normalize_slots(data, config)
    assert [slot.key for slot in slots] == [
        "16900618|08/07/2026|a",
        "16900618|09/07/2026|date",
    ]


def test_normalize_slots_does_not_treat_midnight_date_as_time() -> None:
    config = minimal_config()
    data = {"slots": [{"slotDate": "2026-07-08T00:00:00", "available": True}]}
    slots = normalize_slots(data, config)
    assert slots[0].time is None


def test_format_slot_message() -> None:
    config = minimal_config()
    message = format_slot_message([Slot(date="08/07/2026", time="09:30", site_id="16900618")], config)
    assert "08/07/2026 09:30" in message
    assert "https://transact.nzta.govt.nz/dlv2/practical-test" in message


def test_format_debug_slots_groups_dates_and_times() -> None:
    config = minimal_config()
    slots = [
        Slot(date="06/08/2026", time="09:00", site_id="16900618"),
        Slot(date="06/08/2026", time="10:30", site_id="16900618"),
    ]
    config = config.__class__(**{**config.__dict__, "target_date_from": "01/08/2026", "target_date_to": "31/08/2026"})
    output = format_debug_slots(slots, config, "August")
    assert "06/08/2026" in output
    assert "09:00" in output
    assert "10:30" in output


def test_poll_skips_slot_details_when_no_availability(monkeypatch: pytest.MonkeyPatch) -> None:
    config = minimal_config()
    calls = []

    async def fake_ready(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_post(
        _page: object,
        _config: Config,
        endpoint: str,
        payload: dict[str, object],
        recaptcha_action: str | None = None,
    ) -> dict[str, object]:
        calls.append((endpoint, payload, recaptcha_action))
        return {"dates": []}

    monkeypatch.setattr(watch_nzta, "ensure_nzta_page_ready", fake_ready)
    monkeypatch.setattr(watch_nzta, "nzta_post", fake_post)

    slots = asyncio.run(watch_nzta.poll_nzta_slots(object(), config))

    assert slots == []
    assert len(calls) == 1
    assert calls[0][0] == config.availability_endpoint
    assert calls[0][2] == "TestDater"


def test_poll_uses_slot_action_and_delays_between_slot_details(monkeypatch: pytest.MonkeyPatch) -> None:
    config = minimal_config()
    calls = []
    sleeps = []

    async def fake_ready(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_sleep(seconds: int) -> None:
        sleeps.append(seconds)

    async def fake_post(
        _page: object,
        _config: Config,
        endpoint: str,
        payload: dict[str, object],
        recaptcha_action: str | None = None,
    ) -> dict[str, object]:
        calls.append((endpoint, payload, recaptcha_action))
        if endpoint == config.availability_endpoint:
            return {"dates": ["08/07/2026", "09/07/2026"]}
        return {
            "slots": [
                {
                    "slotDate": payload["slotDate"],
                    "startTime": "09:00",
                    "slotId": f"slot-{payload['slotDate']}",
                }
            ]
        }

    monkeypatch.setattr(watch_nzta, "ensure_nzta_page_ready", fake_ready)
    monkeypatch.setattr(watch_nzta, "nzta_post", fake_post)
    monkeypatch.setattr(watch_nzta.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(watch_nzta.random, "randint", lambda _minimum, _maximum: 4)

    slots = asyncio.run(watch_nzta.poll_nzta_slots(object(), config))

    assert [slot.date for slot in slots] == ["08/07/2026", "09/07/2026"]
    assert [call[2] for call in calls] == ["TestDater", "TestSlot", "TestSlot"]
    assert sleeps == [4]


def test_poll_retries_http_401_with_one_login(monkeypatch: pytest.MonkeyPatch) -> None:
    config = config_with_credentials()
    login_calls = []
    responses: list[dict[str, object] | ManualActionRequired] = [
        ManualActionRequired("unauthorized", status=401),
        {"dates": []},
    ]

    async def fake_ready(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_login(*_args: object, **_kwargs: object) -> None:
        login_calls.append(True)

    async def fake_post(
        _page: object,
        _config: Config,
        _endpoint: str,
        _payload: dict[str, object],
        recaptcha_action: str | None = None,
    ) -> dict[str, object]:
        assert recaptcha_action == "TestDater"
        response = responses.pop(0)
        if isinstance(response, ManualActionRequired):
            raise response
        return response

    monkeypatch.setattr(watch_nzta, "ensure_nzta_page_ready", fake_ready)
    monkeypatch.setattr(watch_nzta, "submit_nzta_login_form", fake_login)
    monkeypatch.setattr(watch_nzta, "nzta_post", fake_post)

    slots = asyncio.run(watch_nzta.poll_nzta_slots(object(), config))

    assert slots == []
    assert login_calls == [True]
    assert responses == []


def test_nzta_response_try_again_later_is_transient(monkeypatch: pytest.MonkeyPatch) -> None:
    config = minimal_config()

    class FakePage:
        async def evaluate(self, *_args: object, **_kwargs: object) -> dict[str, object]:
            return {
                "ok": False,
                "status": 200,
                "data": None,
                "textPrefix": "We're sorry, something went wrong. Please try again later.",
            }

    async def fake_token(*_args: object, **_kwargs: object) -> str:
        return "token"

    monkeypatch.setattr(watch_nzta, "get_recaptcha_token", fake_token)

    with pytest.raises(TransientNztaWarning):
        asyncio.run(watch_nzta.nzta_post(FakePage(), config, config.availability_endpoint, {}, "TestDater"))


def minimal_config() -> Config:
    return Config(
        roxy_base_url="http://10.244.226.217:50000",
        roxy_token="token",
        roxy_workspace_id=52078,
        roxy_dir_id="65685c5955157a78491bc994791ed258",
        roxy_window_name="vtnz",
        cdp_host_override=None,
        telegram_bot_token="telegram",
        telegram_chat_id="chat",
        nzta_page_url="https://transact.nzta.govt.nz/dlv2/practical-test",
        nzta_api_base="https://transact.nzta.govt.nz/dlv2/api",
        nzta_api_key="key",
        nzta_api_version="1.0",
        nzta_class_code="Class1F",
        nzta_test_type=31,
        nzta_location_id="000107",
        nzta_site_id="16900618",
        target_date_from="01/07/2026",
        target_date_to="31/07/2026",
        recaptcha_site_key="site-key",
        recaptcha_action="TestDater",
        recaptcha_slot_action="TestSlot",
        recaptcha_login_action="DriverLicenceLoginDetails",
        nzta_driver_licence_number=None,
        nzta_driver_licence_version=None,
        nzta_last_name=None,
        nzta_date_of_birth=None,
        nzta_extract_is_opted_out=False,
        poll_interval_seconds=300,
        jitter_seconds=20,
        transient_backoff_seconds=1800,
        transient_jitter_seconds=600,
        slot_detail_delay_min_seconds=2,
        slot_detail_delay_max_seconds=6,
        state_path=Path("state.json"),
        lock_path=Path("watcher.lock"),
        curl_path=Path("cURL.txt"),
    )


def config_with_credentials() -> Config:
    config = minimal_config()
    return Config(
        **{
            **config.__dict__,
            "nzta_driver_licence_number": "AA123456",
            "nzta_driver_licence_version": "123",
            "nzta_last_name": "Example",
            "nzta_date_of_birth": "31/03/1995",
        }
    )
