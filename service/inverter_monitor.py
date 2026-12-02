# app/service/inverter_monitor.py
import asyncio, inspect, logging, time
from datetime import datetime, timezone
from app.api import DessAPI, DeviceData
from app.monitoring.inverter_logger import InverterLogger
from app.service.battery_charge_controller import charger_mode
from app.utils.time_utils import smart_sleep
from shared_state.shared_state import shared_state


class InverterMonitor:
    def __init__(self, dess_api: DessAPI, poll_sec: int = 300, solar_controller=None,
                 charge_controller=None, shadow_monitor=None, observation_observer=None,
                 post_charge_observer=None, pre_control_observer=None, request_failure_observer=None):
        self.api      = dess_api
        self.interval = poll_sec
        self.logger   = InverterLogger()                  # файл + Loki
        self.imp      = logging.getLogger("IMPORTANT")    # один раз!
        self._stop    = asyncio.Event()
        self.last_data: DeviceData | None = None
        self.solar_controller = solar_controller
        self.charge_controller = charge_controller
        self.shadow_monitor = shadow_monitor
        self.observation_observer = observation_observer
        self.post_charge_observer = post_charge_observer
        # Current-cycle settings readback, persisted before any control decision.
        self.pre_control_observer = pre_control_observer
        self.request_failure_observer = request_failure_observer
        self._shadow_last_error_log = None
        self._observer_last_error_log = None
        self.clock = lambda: datetime.now(timezone.utc)
        self._post_charge_last_error_log = None
        self._request_observer_last_error_log = None

    async def run(self) -> None:
        while not self._stop.is_set():
            await self.run_once()
            await smart_sleep(self._stop, self.interval)

    async def run_once(self) -> None:
        """One observation cycle in production order (extracted for fake-transport tests)."""
        try:
            try:
                dd = await asyncio.to_thread(self.api.fetch_device_data)
            except Exception as fetch_exc:
                reported = getattr(self.api, "last_request_failures", ())
                errors = tuple(reported) if isinstance(reported, (list, tuple)) else ()
                errors = errors or (fetch_exc,)
                self._report_request_failures(errors, failed_at=self.clock(), telemetry_available=False)
                raise
            received_at = self.clock()
            reported = getattr(self.api, "last_request_failures", ())
            errors = tuple(reported) if isinstance(reported, (list, tuple)) else ()
            if errors:
                self._report_request_failures(errors, failed_at=received_at, telemetry_available=True)
            self.last_data = dd
            self.logger.log(dd)                       # Inverter log
            self._process_business_metrics(dd)
            if self.observation_observer is not None:
                try:
                    self.observation_observer(
                        dd,
                        received_at=received_at,
                        sun_times=shared_state.get("output_shadow_sun_times"),
                    )
                except Exception:
                    now = time.monotonic()
                    if self._observer_last_error_log is None or now - self._observer_last_error_log >= 300:
                        self.imp.exception("[TELEMETRY] observation hand-off failed; monitoring continues")
                        self._observer_last_error_log = now
            if self.solar_controller is not None:
                try:
                    await self.solar_controller.tick()
                except Exception as exc:
                    self.imp.warning(
                        "[INV_MON] solar tick failed: %s",
                        exc,
                        extra={"type": "inverter", "evt": "solar_tick_fail"},
                    )
            if self.pre_control_observer is not None:
                try:
                    await self.pre_control_observer(dd, received_at=received_at)
                except Exception:
                    self.imp.exception("[STATE_OBS] pre-control readback failed; decisions see unknown state")
            if self.charge_controller is not None:
                try:
                    await self.charge_controller.tick(
                        battery_voltage=self.last_data.battery_voltage if self.last_data else None
                    )
                except Exception as exc:
                    self.imp.warning("[INV_MON] charge tick failed: %s", exc,
                        extra={"type": "inverter", "evt": "charge_tick_fail"})
            if self.post_charge_observer is not None:
                try:
                    post_charge_result = self.post_charge_observer(
                        dd,
                        received_at=received_at,
                        evaluated_at=self.clock(),
                    )
                    if inspect.isawaitable(post_charge_result):
                        await asyncio.wait_for(post_charge_result, timeout=max(1.0, self.interval / 2))
                except Exception:
                    now = time.monotonic()
                    if (self._post_charge_last_error_log is None
                            or now - self._post_charge_last_error_log >= 300):
                        self.imp.exception("[WINTER_COORD] post-charge hand-off failed; monitoring continues")
                        self._post_charge_last_error_log = now
            if self.shadow_monitor is not None:
                try:
                    await asyncio.to_thread(
                        self.shadow_monitor.observe, dd, received_at=received_at,
                        evaluated_at=self.clock(),
                        sun_times=shared_state.get("output_shadow_sun_times"),
                    )
                except Exception:
                    now = time.monotonic()
                    if self._shadow_last_error_log is None or now - self._shadow_last_error_log >= 300:
                        self.imp.exception("[OUTPUT_SHADOW] evaluation failed; monitoring continues")
                        self._shadow_last_error_log = now
        except Exception as exc:
            # отправим в Loki причину ошибки
            self.imp.warning("[INV_MON] fetch failed: %s", exc,
                             extra={"type": "inverter", "evt": "fetch_fail"})

    def _report_request_failures(self, errors, *, failed_at, telemetry_available):
        if self.request_failure_observer is None:
            return
        try:
            self.request_failure_observer(errors, failed_at=failed_at,
                                          telemetry_available=telemetry_available)
        except Exception:
            now = time.monotonic()
            if (self._request_observer_last_error_log is None
                    or now - self._request_observer_last_error_log >= 300):
                self.imp.exception("[TELEMETRY] request-failure hand-off failed; monitoring continues")
                self._request_observer_last_error_log = now

    def stop(self):
        self._stop.set()

    def _process_business_metrics(self, dd: DeviceData) -> None:
        """
        Сохраняем актуальные значения в shared_state.
        Теперь ими могут пользоваться другие подсистемы
        (например, логика включения реле по напряжению батареи).
        """
        self.imp.info("[INV_MON] working_state=%r battery_voltage=%r",
                     dd.working_state, dd.battery_voltage)
        shared_state.update(
            battery_voltage=dd.battery_voltage,
            battery_soc=dd.battery_capacity,
            battery_current_chg=dd.battery_charging_current,
            battery_current_dis=dd.battery_discharging_current,
            pv1_voltage=dd.pv1_voltage,
            pv1_power=dd.pv1_power,
            pv2_voltage=dd.pv2_voltage,
            pv2_power=dd.pv2_power,
            pv_total_power=dd.pv_total_power,
            output_voltage=dd.output_voltage,
            output_power=dd.output_power,
            output_apparent_power=dd.output_apparent_power,
            ac_input_voltage=dd.ac_input_voltage,
            ac_input_frequency=dd.ac_input_frequency,
            ac_output_load=dd.ac_output_load,
            working_mode=dd.working_state,
            charger_priority_raw=dd.charger_priority,
            charger_priority=charger_mode(dd.charger_priority),
            output_priority_raw=dd.output_priority,
            mains_status=dd.mains_status,
            timestamp=dd.timestamp,
            inverter_summary=dd.summary(),  # красивая строка для UI
        )
