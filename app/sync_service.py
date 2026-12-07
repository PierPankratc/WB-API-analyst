"""Оркестратор синхронизации остатков: один проход = файл -> план -> батчи в WB -> отчёт.

Как выполняются требования ТЗ:
  1. раз в минуту читать stocks.csv            -> Scheduler (ниже), интервал из настройки;
  2. передавать остатки через официальный API  -> WBClient (chrtId, PUT /api/v3/stocks/{id});
  3. каждый товар видно отдельно               -> батчи + изоляция ошибок дроблением до 1 позиции,
                                                 у каждого сбоя есть barcod/chrtId/ответ WB;
  4. остатки всегда актуальны, задержка недопустима -> перед записью читаем текущие остатки WB
                                                 и шлём только дельту, поэтому полный ассортимент
                                                 (≈3000) обновляется за секунды, а не за 10 минут;
  5. нет файла / пустой файл -> обнулить всё   -> режим reset_all (плюс защита от ложной перезаписи
                                                 и подтверждение оператора при опасном сценарии);
  6. ошибка WB -> повторять                    -> ретраи внутри прохода + перенос в pending и
                                                 повтор на следующих проходах, пока не пройдёт;
  7. подробный лог                             -> HttpAudit пишет запросы/ответы целиком;
  8. страница мониторинга                      -> app/web.py читает состояние из Store.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .audit import HttpAudit, now_iso
from .config import Settings, normalize_warehouse_name
from .csv_parser import Issue, NO_WAREHOUSE, Snapshot, read_csv_file
from .marking import CodeLedger, build_supply_plan, load_codes
from .storage import Store, trim_issues
from .wb_client import WBClient, WBError

MODE_DELTA = "delta"
MODE_FULL = "full"
MODE_RESET = "reset_all"
MODE_SHRINK = "shrink_guard"
MODE_SKIP = "skipped"

STATUS_OK = "ok"
STATUS_PARTIAL = "ok_with_errors"
STATUS_ERROR = "error"
STATUS_WAIT_WAREHOUSE = "awaiting_warehouse_confirmation"
STATUS_WAIT_RESET = "awaiting_reset_confirmation"


@dataclass
class Catalog:
    """Связка баркод <-> chrtId, собранная из карточек WB (+ признак маркировки)."""

    chrt_to_skus: dict[int, list[str]] = field(default_factory=dict)
    sku_to_chrts: dict[str, list[int]] = field(default_factory=dict)
    chrt_to_nm: dict[int, int | None] = field(default_factory=dict)
    chrt_to_vendor: dict[int, str] = field(default_factory=dict)
    chrt_to_marked: dict[int, bool] = field(default_factory=dict)
    cards: int = 0
    source: str = "api"
    fetched_at: str = ""
    stale: bool = False

    @property
    def chrt_ids(self) -> list[int]:
        return list(self.chrt_to_skus)

    @property
    def marked_chrts(self) -> list[int]:
        """Размеры, которые сама карточка WB помечает как маркированные (needKiz/kizMarked)."""
        return [cid for cid, flag in self.chrt_to_marked.items() if flag]

    def is_marked(self, chrt_id: int) -> bool:
        return bool(self.chrt_to_marked.get(int(chrt_id)))

    @classmethod
    def from_rows(cls, rows: list[dict], source: str = "cache", cards: int = 0) -> "Catalog":
        cat = cls(source=source, cards=cards or len({r.get("nm_id") for r in rows}))
        if rows:
            cat.fetched_at = rows[0].get("updated_at", "")
        for row in rows:
            cid = int(row["chrt_id"])
            skus = [str(s) for s in (row.get("skus") or [])]
            cat.chrt_to_skus[cid] = skus
            cat.chrt_to_nm[cid] = row.get("nm_id")
            cat.chrt_to_vendor[cid] = row.get("vendor_code") or ""
            cat.chrt_to_marked[cid] = bool(row.get("need_kiz")) or bool(row.get("kiz_marked"))
            for sku in skus:
                cat.sku_to_chrts.setdefault(sku, []).append(cid)
        return cat


@dataclass
class WarehouseTarget:
    """Один склад, который сервис обновляет: склад WB + имя этого склада в выгрузке.

    Складская программа пишет короче («Люберцы»), кабинет WB — длиннее («Склад Люберцы»),
    поэтому связь хранится отдельно и разрешается в resolve_warehouses().
    """

    warehouse_id: int
    warehouse_name: str      # имя из кабинета WB
    export_name: str         # имя из колонки «склад» выгрузки (NO_WAREHOUSE, если колонки нет)
    office_id: int | None = None
    by: str = "map"          # map | config | confirmed | auto | single

    def as_dict(self) -> dict:
        return {
            "warehouse_id": self.warehouse_id,
            "warehouse_name": self.warehouse_name,
            "export_name": self.export_name,
            "office_id": self.office_id,
            "by": self.by,
        }


@dataclass
class Plan:
    """Что именно надо отправить в WB для одного склада: chrtId -> остаток + всё, что не вошло."""

    desired: dict[int, int] = field(default_factory=dict)
    sku_of: dict[int, str] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)
    unknown_barcodes: list[str] = field(default_factory=list)
    mode: str = MODE_DELTA
    warehouse_id: int | None = None
    export_name: str = NO_WAREHOUSE

    @property
    def error_issues(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "error"]


@dataclass
class PassReport:
    """Итог одного прохода — именно эти цифры видит страница мониторинга."""

    run_id: int = 0
    trigger: str = "timer"
    mode: str = MODE_DELTA
    status: str = STATUS_OK
    message: str = ""
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int = 0
    counters: dict = field(default_factory=dict)
    issues: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    gate: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in (STATUS_OK, STATUS_PARTIAL)

    def as_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "trigger": self.trigger,
            "mode": self.mode,
            "status": self.status,
            "message": self.message,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "counters": self.counters,
            "issues": self.issues,
            "errors": self.errors,
            "gate": self.gate,
        }


class SyncService:
    """Главный сервис: склад, каталог, план обновления, батчи, ретраи, отчёт."""

    def __init__(self, settings: Settings, store: Store, client: WBClient, audit: HttpAudit, logger):
        self.s = settings
        self.store = store
        self.client = client
        self.audit = audit
        self.log = logger
        self.lock = asyncio.Lock()
        self.catalog: Catalog | None = None
        self.state = {
            "running": False,
            "last_report": None,
            "gate": None,
            "pass_started_at": "",
            "next_run_at": "",
            "passes": 0,
        }
        # Бюджет HTTP-запросов текущего прохода (пересобирается в apply_changes)
        self._requests_left = 0
        self._budget_logged = False
    def _match_target(
        self, export_name: str, by_norm: dict[str, list[dict]], confirmed: dict[int, dict], active: list[dict]
    ) -> WarehouseTarget | None:
        """Сопоставляет имя склада из выгрузки со складом WB. None — если однозначно нельзя.

        Порядок источников (от явного к догадливому): привязка оператора со страницы ->
        настройка WAREHOUSE_MAP -> единственное точное совпадение нормализованного имени ->
        ранее подтверждённый склад с тем же именем -> WB_WAREHOUSE_ID, если его имя совпало.
        «Первого попавшегося» не бывает: неверный склад означал бы обнуление чужих остатков.
        """
        if export_name == NO_WAREHOUSE:
            # Колонки «склад» в выгрузке нет: прежний односкладный режим.
            wid = None
            if self.s.warehouse_id:
                wid, by = int(self.s.warehouse_id), "config"
            elif len(confirmed) == 1:
                wid, by = next(iter(confirmed)), "confirmed"
            elif len(active) == 1:
                w = active[0]
                return WarehouseTarget(int(w["id"]), w.get("name", ""), export_name, w.get("officeId"), "single")
            else:
                return None
            w = next((x for x in active if int(x.get("id", 0)) == wid), None)
            return (
                WarehouseTarget(int(w["id"]), w.get("name", ""), export_name, w.get("officeId"), by) if w else None
            )

        key = normalize_warehouse_name(export_name)
        links = self.store.warehouse_links()
        if key in links:
            wid, by = int(links[key]), "operator"
        elif key in self.s.warehouse_map:
            wid, by = int(self.s.warehouse_map[key]), "map"
        else:
            cands = by_norm.get(key, [])
            if len(cands) == 1:
                w = cands[0]
                return WarehouseTarget(int(w["id"]), w.get("name", ""), export_name, w.get("officeId"), "auto")
            if len(cands) > 1:
                return None  # несколько складов WB с одним именем — только ручная привязка
            for wid_c, _rec in confirmed.items():
                w = next((x for x in active if int(x.get("id", 0)) == wid_c), None)
                if w and normalize_warehouse_name(w.get("name", "")) == key:
                    return WarehouseTarget(int(w["id"]), w.get("name", ""), export_name, w.get("officeId"), "confirmed")
            if self.s.warehouse_id:
                w = next((x for x in active if int(x.get("id", 0)) == int(self.s.warehouse_id)), None)
                if w and normalize_warehouse_name(w.get("name", "")) == key:
                    return WarehouseTarget(int(w["id"]), w.get("name", ""), export_name, w.get("officeId"), "config")
            return None

        w = next((x for x in active if int(x.get("id", 0)) == wid), None)
        if w is None:
            return None
        return WarehouseTarget(int(w["id"]), w.get("name", ""), export_name, w.get("officeId"), by)


    # ---------------- склады ----------------
    async def resolve_warehouses(self, snap: Snapshot) -> tuple[list[WarehouseTarget], list[dict], list[str], str]:
        """Определяет, какие склады WB этот проход обязан обновить.

        Возвращает (цели, активные склады, имена из выгрузки без сопоставления, сообщение).
        Имена без сопоставления — причина остановиться: остатки такого склада не уедут никуда,
        а их размеры на известных складах получили бы ложный ноль.
        """
        try:
            warehouses = await self.client.get_warehouses()
        except WBError as exc:
            self.log.error("WAREHOUSES_FAILED %s", exc.short())
            return [], [], [], f"Не удалось получить список складов: {exc.short()}"

        active = [w for w in warehouses if not w.get("isDeleting")]
        by_norm: dict[str, list[dict]] = {}
        for w in active:
            by_norm.setdefault(normalize_warehouse_name(w.get("name", "")), []).append(w)
        confirmed = self.store.confirmed_warehouses()

        export_names = snap.warehouse_names if snap.has_warehouse_column else [NO_WAREHOUSE]
        targets: list[WarehouseTarget] = []
        unresolved: list[str] = []
        for name in export_names:
            target = self._match_target(name, by_norm, confirmed, active)
            if target is None:
                unresolved.append(name)
                continue
            targets.append(target)
            # Единственный склад и точное совпадение имени подтверждаем, чтобы следующая
            # перезапись файла не останавливала сервис (прежнее поведение сохранено).
            if target.by in ("single", "auto"):
                self.store.confirm_warehouse(target.warehouse_id, target.warehouse_name, by=target.by)

        if not targets and not unresolved:
            return [], active, [], "На аккаунте нет ни одного активного склада FBS"
        parts = [
            f"{t.export_name or '(колонки склада нет)'} -> {t.warehouse_name} (id={t.warehouse_id}, {t.by})"
            for t in targets
        ]
        message = "Склады прохода: " + "; ".join(parts) if parts else "Склады не сопоставлены"
        if unresolved:
            message += (
                "; не сопоставлены имена выгрузки: "
                + ", ".join(repr(n or "(пусто)") for n in unresolved)
                + " — привяжите их настройкой WAREHOUSE_MAP или на странице мониторинга"
            )
        self.log.info("WAREHOUSES_RESOLVED целей=%d несопоставленных=%d %s", len(targets), len(unresolved), message)
        return targets, active, unresolved, message

    async def resolve_warehouse(self) -> tuple[int | None, list[dict], str]:
        """Прежний однскладный интерфейс (--check и внешние скрипты): первая цель прохода."""
        snap = read_csv_file(self.s.stocks_csv_path, self.s.max_amount)
        targets, active, _unresolved, message = await self.resolve_warehouses(snap)
        return (targets[0].warehouse_id if targets else None), active, message

    # ---------------- каталог ----------------
    async def ensure_catalog(self, force: bool = False) -> Catalog:
        """Возвращает связку баркод <-> chrtId. По возможности из кэша SQLite, иначе из Content API."""
        info = self.store.catalog_info()
        fresh = False
        if info.get("fetched_at") and info.get("count"):
            try:
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(str(info["fetched_at"]))).total_seconds()
                fresh = age < self.s.catalog_ttl
            except ValueError:
                fresh = False
        if fresh and not force:
            cat = Catalog.from_rows(self.store.load_catalog(), source="cache")
            self.catalog = cat
            return cat

        self.log.info("CATALOG_REFRESH force=%s", force)
        rows: list[dict] = []
        cards = 0
        async for card in self.client.iter_cards():
            cards += 1
            for size in card.get("sizes") or []:
                cid = size.get("chrtID") or size.get("chrtId")
                if cid is None:
                    continue
                rows.append(
                    {
                        "chrt_id": int(cid),
                        "nm_id": card.get("nmID") or card.get("nmId"),
                        "skus": [str(s) for s in (size.get("skus") or [])],
                        "vendor_code": card.get("vendorCode") or "",
                        # Признаки маркировки Честного знака из карточки WB. На учебном стенде
                        # они всегда false у всех карточек, поэтому основным источником остаётся
                        # MARKED_VENDOR_CODES; здесь — поддержка боевого контура без правок кода.
                        "need_kiz": bool(card.get("needKiz")),
                        "kiz_marked": bool(card.get("kizMarked")),
                    }
                )
        if not rows:
            cached = self.store.load_catalog()
            if cached:
                self.log.warning("CATALOG_EMPTY использую кэш (%d записей)", len(cached))
                cat = Catalog.from_rows(cached, source="cache-stale", cards=cards)
                cat.stale = True
                self.catalog = cat
                return cat
            raise RuntimeError("Content API вернул ноль карточек, и кэш пуст")

        self.store.replace_catalog(rows)
        cat = Catalog.from_rows(rows, source="api", cards=cards)
        self.catalog = cat
        self.log.info(
            "CATALOG_LOADED карточек=%d размеров=%d баркодов=%d", cards, len(rows), len(cat.sku_to_chrts)
        )
        return cat


    # ---------------- план обновления ----------------
    def build_plan(self, snap: Snapshot, catalog: Catalog, mode: str, target: WarehouseTarget | None = None) -> Plan:
        """Превращает выгрузку в план «chrtId -> остаток» для одного склада.

        Правила:
          * берутся только остатки склада target.export_name (колонка «склад» выгрузки);
          * баркоды, которых нет в карточках WB, в план не попадают (их некуда отправлять) —
            они идут в отчёт как SKU_NOT_IN_CATALOG;
          * размеры WB, чьи баркоды не попали в выгрузку этого склада, получают 0
            (не продать лишнего);
          * если у одного размера несколько баркодов с разными остатками — 0 + ошибка в отчёт;
          * при недоступной выгрузке (mode=reset_all) обнуляются все размеры склада.
        """
        export_name = target.export_name if target else NO_WAREHOUSE
        plan = Plan(mode=mode, warehouse_id=int(target.warehouse_id) if target else None, export_name=export_name)
        plan.issues.extend(snap.scoped_issues(export_name))

        items = snap.items_for(export_name)
        if mode == MODE_RESET:
            for cid, skus in catalog.chrt_to_skus.items():
                plan.desired[cid] = 0
                plan.sku_of[cid] = skus[0] if skus else ""
            reason = snap.error or "файл выгрузки пуст или в нём нет годных строк"
            plan.issues.append(
                Issue(
                    "RESET_ALL",
                    f"Выгрузка недоступна ({reason}) — обнуляем все {len(plan.desired)} размеров склада "
                    f"{target.warehouse_name if target else ''} (id={plan.warehouse_id})",
                    warehouse=export_name,
                )
            )
            return plan

        for cid, skus in catalog.chrt_to_skus.items():
            plan.sku_of[cid] = skus[0] if skus else ""
            seen: dict[int, list[str]] = {}
            for sku in skus:
                item = items.get(sku)
                if item is not None:
                    seen.setdefault(item.amount, []).append(sku)
            if not seen:
                plan.desired[cid] = 0
                plan.issues.append(
                    Issue(
                        "NOT_IN_EXPORT",
                        "Ни один баркод размера не попал в выгрузку этого склада — отправляем 0, "
                        "чтобы не продать лишнего",
                        barcode=",".join(skus),
                        applied=0,
                        warehouse=export_name,
                    )
                )
                continue
            if len(seen) > 1:
                amounts = sorted(seen)
                applied = 0
                if self.s.conflict_policy == "min":
                    applied = max(0, amounts[0])
                elif self.s.conflict_policy == "max":
                    applied = min(amounts[-1], self.s.max_amount)
                plan.desired[cid] = applied
                plan.issues.append(
                    Issue(
                        "CHRT_CONFLICT",
                        f"Размер {cid} закрыт несколькими баркодами с разными остатками {amounts} — "
                        f"отправляем {applied} (политика CONFLICT_POLICY={self.s.conflict_policy})",
                        barcode=",".join(skus),
                        applied=applied,
                        warehouse=export_name,
                    )
                )
                continue
            amount = next(iter(seen))
            plan.desired[cid] = amount
            plan.sku_of[cid] = seen[amount][0]

        unknown = [b for b in items if b not in catalog.sku_to_chrts]
        plan.unknown_barcodes = sorted(unknown)
        for barcode in plan.unknown_barcodes:
            item = items[barcode]
            plan.issues.append(
                Issue(
                    "SKU_NOT_IN_CATALOG",
                    f"Баркод нет среди карточек WB — остаток {item.amount} отправить некуда",
                    barcode=barcode,
                    line_no=item.line_no,
                    raw=item.raw,
                    warehouse=export_name,
                )
            )
        return plan

    def reset_signature(self, mode: str, snap: Snapshot, known: int, warehouse_id: int | None = None) -> str:
        """Подпись опасного сценария: подтверждение действует только для неё, а не «навсегда».

        Склад в подписи обязателен: иначе подтверждение обнуления одного склада молча
        разрешило бы обнулить другой.
        """
        wh = int(warehouse_id) if warehouse_id is not None else 0
        return f"{mode}:{wh}:{known}:{snap.signature()}"

    def confirmation_needed(
        self,
        mode: str,
        signature: str,
        covered: int,
        known: int,
        prev_covered: int = 0,
        target: WarehouseTarget | None = None,
    ) -> tuple[bool, dict]:
        """Нужно ли остановиться и ждать подтверждения оператора."""
        if not self.s.require_confirmation or self.s.auto_confirm_reset:
            return False, {}
        confirmed = self.store.kv_get("reset_confirmed") or {}
        if confirmed.get("signature") == signature:
            return False, {}
        where = f"склад {target.warehouse_name} (id={target.warehouse_id})" if target else "склад"
        if mode == MODE_RESET:
            message = (
                f"Файл выгрузки отсутствует или пуст. По ТЗ остатки нужно обнулить, но это "
                f"обнулит весь {where} ({known} размеров). Подтвердите действие на странице "
                "мониторинга, флагом --confirm-reset или настройкой AUTO_CONFIRM_RESET=true."
            )
        else:
            message = (
                f"Выгрузка склада {target.warehouse_name if target else ''} резко усохла: было покрыто "
                f"{prev_covered} размеров, стало {covered} (порог {int(self.s.reset_guard_ratio * 100)}%). "
                f"Непокрытые размеры получат 0 — всего на складе {known} размеров. Возможно, складская "
                "программа выгрузила файл частично: подтвердите обнуление или разберитесь с выгрузкой."
            )
        return True, {
            "type": STATUS_WAIT_RESET,
            "signature": signature,
            "mode": mode,
            "message": message,
            "covered": covered,
            "prev_covered": prev_covered,
            "known": known,
            "warehouse_id": int(target.warehouse_id) if target else None,
            "warehouse_name": target.warehouse_name if target else "",
            "export_warehouse": target.export_name if target else NO_WAREHOUSE,
        }

    # ---------------- чтение текущего состояния WB ----------------
    async def read_current(self, warehouse_id: int, chrt_ids: list[int]) -> tuple[dict[int, int], bool, Issue | None]:
        """Читает остатки WB.

        Возвращает (остатки, удалось_ли_прочитать, предупреждение). Флаг успеха важен: пустой
        ответ («на складе нет ни одной записи») — это НЕ отказ. Если путать их между собой,
        локальный снимок начнёт подменять реальный ноль на складе, и мы перестанем отправлять
        остатки, которые склад уже потерял.
        """
        try:
            return await self.client.get_stocks(warehouse_id, chrt_ids), True, None
        except WBError as exc:
            self.log.error("STOCKS_READ_FAILED %s", exc.short())
            return {}, False, Issue(
                "STOCKS_READ_FAILED",
                f"Текущие остатки WB прочитать не удалось ({exc.short()}) — сверяюсь с локальным снимком",
            )


    # ---------------- отправка батчами ----------------
    def _mark_budget_exceeded(self, failed: list[dict], batch: list[tuple[int, int, str]]) -> None:
        """Позиции, до которых не хватило бюджета запросов: повторятся в следующем проходе."""
        if not self._budget_logged:
            self.log.error("REQUEST_BUDGET_EXCEEDED бюджет=%d — остаток переносится в следующий проход",
                           self.s.max_requests_per_pass)
            self._budget_logged = True
        for cid, amt, sku in batch:
            failed.append(
                {
                    "chrt_id": int(cid),
                    "sku": sku,
                    "amount": int(amt),
                    "status": None,
                    "code": "REQUEST_BUDGET_EXCEEDED",
                    "error": f"Исчерпан бюджет запросов на проход ({self.s.max_requests_per_pass})",
                    "detail": "",
                    "request_id": "",
                    "attempts": 0,
                }
            )

    async def apply_changes(self, warehouse_id: int, changes: list[tuple[int, int, str]]) -> tuple[list[int], list[dict]]:
        """Отправляет изменения склада батчами по WB_BATCH_SIZE.

        Возвращает (успешные chrtId, список сбоев). Бюджет запросов (`self._requests_left`)
        устанавливается один раз на проход в _finish_pass: лимит WB считается по аккаунту,
        поэтому на два склада его надо делить, а не восстанавливать для каждого.
        """
        ok: list[int] = []
        failed: list[dict] = []
        batches = list(WBClient.chunk(changes, self.s.batch_size))
        self.log.info(
            "SEND_START склад=%s позиций=%d батчей=%d бюджет_осталось=%d",
            warehouse_id, len(changes), len(batches), self._requests_left,
        )
        for batch in batches:
            if self._requests_left <= 0:
                self._mark_budget_exceeded(failed, batch)
                continue
            await self._send_batch(warehouse_id, batch, ok, failed)
        self.log.info("SEND_DONE склад=%s обновлено=%d сбоев=%d", warehouse_id, len(ok), len(failed))
        return ok, failed

    async def _send_batch(
        self,
        warehouse_id: int,
        batch: list[tuple[int, int, str]],
        ok: list[int],
        failed: list[dict],
        depth: int = 0,
    ) -> None:
        """Один батч: попытка -> при ПОСТОЯННОЙ отказе дробление до конкретной позиции.

        Дробим только когда ошибка постоянная (400/409/422 — WB отверг содержимое): так мы
        находим виновника и отправляем здоровые позиции. При временном отказе (429, 5xx, сеть)
        дробление бессмысленно и вредно: лимиты не пройдут ни с какой позиции, а батч из 1000
        превратится в тысячи запросов. Такой батч целиком уходит в очередь повторов и
        повторяется в следующем проходе.
        """
        if self._requests_left <= 0:
            self._mark_budget_exceeded(failed, batch)
            return
        self._requests_left -= 1
        payload = [{"chrtId": int(cid), "amount": int(amt)} for cid, amt, _ in batch]
        try:
            status, data, headers = await self.client.put_stocks(warehouse_id, payload)
        except WBError as exc:
            splittable = (
                len(batch) > 1
                and self.s.isolate_errors
                and not exc.retryable
                and depth < 12
                and self._requests_left > 0
            )
            if splittable:
                mid = len(batch) // 2
                self.log.warning(
                    "BATCH_SPLIT позиций=%d глубина=%d причина=%s", len(batch), depth, exc.short()
                )
                await self._send_batch(warehouse_id, batch[:mid], ok, failed, depth + 1)
                await self._send_batch(warehouse_id, batch[mid:], ok, failed, depth + 1)
                return
            self.log.error(
                "%s попытки=%d HTTP=%s код=%s requestId=%s позиции=%d временная=%s",
                "BATCH_REJECTED" if exc.retryable else "STOCK_UPDATE_FAILED",
                exc.attempts, exc.status, exc.code, exc.request_id, len(batch), exc.retryable,
            )
            for cid, amt, sku in batch:
                failed.append(
                    {
                        "chrt_id": int(cid),
                        "sku": sku,
                        "amount": int(amt),
                        "status": exc.status,
                        "code": exc.code or ("RATE_LIMITED" if exc.status == 429 else "WB_ERROR"),
                        "error": exc.message,
                        "detail": (exc.body or "")[:800],
                        "request_id": exc.request_id,
                        "attempts": exc.attempts,
                    }
                )
            return

        bad = self._item_errors(data, batch)
        if not bad:
            ok.extend(int(cid) for cid, _, _ in batch)
            return

        good = [row for row in batch if int(row[0]) not in bad]
        subset = [row for row in batch if int(row[0]) in bad]
        ok.extend(int(cid) for cid, _, _ in good)
        if (
            len(subset) < len(batch)
            and len(batch) > 1
            and self.s.isolate_errors
            and depth < 12
            and self._requests_left > 0
        ):
            self.log.warning("PARTIAL_BATCH WB отклонил %d из %d — повторяю только отклонённые", len(subset), len(batch))
            await self._send_batch(warehouse_id, subset, ok, failed, depth + 1)
            return
        for cid, amt, sku in subset:
            failed.append(
                {
                    "chrt_id": int(cid),
                    "sku": sku,
                    "amount": int(amt),
                    "status": status,
                    "code": "WB_ITEM_REJECTED",
                    "error": bad.get(int(cid), "WB отклонил позицию"),
                    "detail": "",
                    "request_id": headers.get("x-request-id", ""),
                    "attempts": 1,
                }
            )
        self.log.error("STOCK_UPDATE_FAILED позиции=%d WB отклонил их в ответе 200: %s", len(subset), list(bad.items())[:5])

    @staticmethod
    def _item_errors(data, batch: list[tuple[int, int, str]]) -> dict[int, str]:
        """Разбирает частичные ошибки в ответе WB (errors.ids / errors.stocks / errors)."""
        out: dict[int, str] = {}
        if not isinstance(data, dict):
            return out
        errs = data.get("errors")
        if not errs:
            return out
        by_sku = {str(sku): int(cid) for cid, _, sku in batch}

        def add(cid, msg):
            if cid is None:
                return
            try:
                out[int(cid)] = str(msg)[:300]
            except (TypeError, ValueError):
                return

        def walk(node):
            if isinstance(node, dict):
                cid = node.get("chrtId") or node.get("chrtID") or node.get("id")
                if cid is None and node.get("sku"):
                    cid = by_sku.get(str(node["sku"]))
                msg = node.get("message") or node.get("error") or node.get("title") or "WB отклонил позицию"
                if cid is not None:
                    add(cid, msg)
                else:
                    for value in node.values():
                        walk(value)
            elif isinstance(node, (list, tuple)):
                for value in node:
                    walk(value)
            elif isinstance(node, (int, str)):
                try:
                    add(int(node), "WB отклонил позицию")
                except (TypeError, ValueError):
                    add(by_sku.get(str(node)), "WB отклонил позицию")

        if isinstance(errs, dict):
            for key in ("ids", "stocks", "other", "sks"):
                if key in errs:
                    walk(errs[key])
        else:
            walk(errs)
        return out


    # ---------------- один проход ----------------
    async def run_pass(self, trigger: str = "timer", force_full: bool = False) -> PassReport:
        """Точка входа: один проход под mutex (ручной запуск не перекрывается с плановым)."""
        async with self.lock:
            self.state["running"] = True
            self.state["gate"] = None
            self.state["pass_started_at"] = now_iso()
            self._stats_start = {
                key: self.client.stats.get(key, 0) for key in ("requests", "retries", "rate_limited", "errors")
            }
            run_id = self.store.start_run(trigger, MODE_DELTA)
            report = PassReport(run_id=run_id, trigger=trigger, started_at=self.state["pass_started_at"])
            t0 = time.monotonic()
            try:
                await self._pass(report, force_full)
            except Exception as exc:  # noqa: BLE001 - один сломанный проход не роняет сервис
                self.log.exception("PASS_CRASH")
                report.status = STATUS_ERROR
                report.message = f"{type(exc).__name__}: {exc}"
            finally:
                report.duration_ms = int((time.monotonic() - t0) * 1000)
                report.finished_at = now_iso()
                self._persist(report)
                self.state["running"] = False
                self.state["last_report"] = report.as_dict()
                self.state["passes"] += 1
            return report

    async def _pass(self, report: PassReport, force_full: bool) -> None:
        self.log.info(
            "PASS_START trigger=%s склад_из_настройки=%s карта_складов=%s файл=%s",
            report.trigger, self.s.warehouse_id, self.s.warehouse_map or "-", self.s.stocks_csv_path,
        )

        # 1. Выгрузка (имена складов из неё нужны для выбора складов прохода).
        #    Если файла нет или он пуст/битый — перечитываем: складская программа может
        #    перезаписывать stocks.csv неатомарно.
        snap = read_csv_file(self.s.stocks_csv_path, self.s.max_amount)
        if not snap.usable:
            self.log.warning(
                "CSV_UNUSABLE blocked=%s %s — перечитаю через %.1f с",
                snap.blocked, snap.error or "файл пуст", self.s.file_stability_delay,
            )
            await asyncio.sleep(self.s.file_stability_delay)
            again = read_csv_file(self.s.stocks_csv_path, self.s.max_amount)
            if again.usable and not snap.usable:
                report.issues.append(
                    Issue(
                        "CSV_REREAD_OK",
                        "Первое чтение выгрузки не удалось (файл перезаписывался), второе — нормально",
                    ).as_dict()
                )
            snap = again

        # 1а. Файл существует, но читается плохо (его держит складская программа) — это НЕ случай
        #     «остатков нет». Обнулять склад из-за блокировки нельзя: проход пропускается целиком,
        #     в WB не уходит ни один запрос, остатки остаются как были, ошибка видна на странице.
        if snap.blocked and not snap.usable:
            report.mode = MODE_SKIP
            report.status = STATUS_ERROR
            report.message = (
                f"Файл выгрузки существует, но не читается ({snap.error}). Проход пропущен: "
                "остатки на WB не менялись. Повторю через минуту."
            )
            report.issues.append(
                Issue("CSV_LOCKED", report.message, line_no=None, raw=str(self.s.stocks_csv_path)).as_dict()
            )
            report.counters.update(
                {
                    "file_exists": int(snap.exists),
                    "file_empty": int(snap.empty),
                    "file_blocked": 1,
                    "file_size": snap.size,
                    "csv_rows": 0,
                    "csv_positions": 0,
                    "planned": 0,
                    "updated": 0,
                    "failed": 0,
                }
            )
            self.log.error("PASS_SKIPPED %s", report.message)
            return

        report.counters.update(
            {
                "csv_rows": snap.rows_data,
                "csv_positions": snap.positions,
                "csv_warehouses": snap.counts()["warehouses"],
                "file_exists": int(snap.exists),
                "file_empty": int(snap.empty),
                "file_blocked": 0,
                "file_size": snap.size,
                "file_sha": snap.sha256[:16],
            }
        )
        # 2. Склады прохода: имена из колонки «склад» должны разрешиться в warehouseId.
        #    Несопоставленное имя останавливает проход: остатки такого склада не уедут никуда,
        #    а его размеры на известных складах получили бы ложный ноль.
        targets, warehouses, unresolved, message = await self.resolve_warehouses(snap)
        report.message = message
        report.counters["warehouse_id"] = targets[0].warehouse_id if targets else None
        report.counters["warehouses"] = [t.as_dict() for t in targets]
        if not targets or unresolved:
            report.status = STATUS_ERROR if not warehouses else STATUS_WAIT_WAREHOUSE
            report.gate = {
                "type": STATUS_WAIT_WAREHOUSE,
                "message": message,
                "unresolved": unresolved,
                "warehouses": [
                    {"id": w.get("id"), "name": w.get("name"), "office_id": w.get("officeId")}
                    for w in warehouses
                ],
            }
            report.issues.append(Issue("WAREHOUSE_GATE", message).as_dict())
            self.state["gate"] = report.gate
            self.log.warning("AWAITING_CONFIRMATION %s", message)
            return

        # 3. Каталог карточек (баркод <-> chrtId + признак маркировки)
        catalog = await self.ensure_catalog()
        known = len(catalog.chrt_to_skus)
        report.counters.update(
            {
                "catalog": known,
                "catalog_source": catalog.source,
                "catalog_cards": catalog.cards,
                "catalog_marked": len(catalog.marked_chrts),
            }
        )
        if catalog.stale:
            report.issues.append(
                Issue("CATALOG_FROM_CACHE", "Карточки взяты из кэша: Content API не ответил").as_dict()
            )
        if known == 0:
            report.status = STATUS_ERROR
            report.message = "В кабинете нет ни одной карточки с размерами — обновлять нечего"
            return

        # 4. Режим и план по каждому складу. «Усыхание» сравниваем с прошлым проходом этого же
        #    склада: выгрузка вправе покрывать часть ассортимента, но не должна внезапно терять её.
        prev_covered_map = self.store.load_covered()
        plans: dict[int, Plan] = {}
        covered_map: dict[int, int] = {}
        mode_rank = {MODE_DELTA: 0, MODE_SHRINK: 1, MODE_RESET: 2}
        worst_mode = MODE_DELTA
        for target in targets:
            items = snap.items_for(target.export_name)
            if snap.usable:
                covered = sum(1 for _cid, skus in catalog.chrt_to_skus.items() if any(s in items for s in skus))
                prev = int(prev_covered_map.get(int(target.warehouse_id), 0))
                mode = MODE_SHRINK if prev and covered < prev * self.s.reset_guard_ratio else MODE_DELTA
            else:
                covered = 0
                mode = MODE_RESET
            covered_map[int(target.warehouse_id)] = covered
            if mode == MODE_SHRINK:
                report.issues.append(
                    Issue(
                        "SHRINK_DETECTED",
                        f"Склад {target.warehouse_name} (id={target.warehouse_id}): покрытие упало с {prev} "
                        f"до {covered} размеров (порог {int(self.s.reset_guard_ratio * 100)}%) — непокрытые "
                        "отправлены в 0. Проверьте, не выгрузила ли складская программа частичный файл.",
                        warehouse=target.export_name,
                    ).as_dict()
                )
            if mode_rank[mode] > mode_rank[worst_mode]:
                worst_mode = mode
            plans[int(target.warehouse_id)] = self.build_plan(snap, catalog, mode, target)

        report.mode = worst_mode
        report.counters["covered"] = sum(covered_map.values())
        report.counters["covered_by_warehouse"] = covered_map
        report.issues.extend([i.as_dict() for plan in plans.values() for i in plan.issues])
        report.counters["unknown_barcodes"] = sum(len(p.unknown_barcodes) for p in plans.values())

        await self._finish_pass(report, targets, plans, catalog, snap, known, covered_map, prev_covered_map, force_full)


    async def _finish_pass(
        self,
        report: PassReport,
        targets: list[WarehouseTarget],
        plans: dict[int, Plan],
        catalog: Catalog,
        snap: Snapshot,
        known: int,
        covered_map: dict[int, int],
        prev_covered_map: dict[int, int],
        force_full: bool,
    ) -> None:
        # 5. Опасные режимы (нет файла / выгрузка резко усохла) проверяются по каждому складу
        #    отдельно: один склад мог покрыться полностью, а другой — нет. Подтверждения требует
        #    хоть один склад -> весь проход останавливается, в WB не уходит ни один запрос.
        for target in targets:
            plan = plans[int(target.warehouse_id)]
            if plan.mode not in (MODE_RESET, MODE_SHRINK):
                continue
            sig = self.reset_signature(plan.mode, snap, known, target.warehouse_id)
            need, gate = self.confirmation_needed(
                plan.mode,
                sig,
                covered_map[int(target.warehouse_id)],
                known,
                int(prev_covered_map.get(int(target.warehouse_id), 0)),
                target,
            )
            if need:
                report.status = STATUS_WAIT_RESET
                report.gate = gate
                report.message = gate.get("message", "")
                self.state["gate"] = gate
                self.log.warning("AWAITING_CONFIRMATION %s", report.message)
                return
            self.store.kv_set(
                "reset_confirmed",
                {
                    "signature": sig,
                    "at": now_iso(),
                    "by": "auto",
                    "warehouse_id": int(target.warehouse_id),
                },
            )

        # Бюджет запросов — один на весь проход: лимит WB считается по аккаунту, а не по складу.
        self._requests_left = self.s.max_requests_per_pass
        self._budget_logged = False

        snapshot = self.store.load_snapshot()
        totals = {"planned": 0, "updated": 0, "failed": 0, "unchanged": 0, "absent_zero": 0, "stocks_read": 0}
        by_warehouse: dict[str, dict] = {}
        for target in targets:
            plan = plans[int(target.warehouse_id)]
            result = await self._send_warehouse_plan(report, target, plan, snapshot, force_full)
            by_warehouse[str(target.warehouse_id)] = result
            for key in totals:
                totals[key] += result.get(key, 0)
            if plan.mode == MODE_DELTA:
                self.store.save_covered(target.warehouse_id, covered_map[int(target.warehouse_id)])

        # 8. Маркировка Честного знака: какие задания по маркированным товарам обеспечены кодами
        if self.s.marked_set or catalog.marked_chrts:
            marking = build_supply_plan(self.s, catalog, snap, targets)
            report.issues.extend(i.as_dict() for i in marking.issues)
            report.counters["marking"] = marking.counters()
            self.state["supply_plan"] = marking.as_dict()
        else:
            self.state.pop("supply_plan", None)

        report.counters.update(totals)
        report.counters["by_warehouse"] = by_warehouse
        report.counters["requests_budget_left"] = self._requests_left
        report.status = STATUS_OK if not report.errors else STATUS_PARTIAL

        names = ", ".join(f"{t.warehouse_name} (id={t.warehouse_id})" for t in targets)
        report.message = (
            f"Склады {names}: обновлено {totals['updated']}, без изменений "
            f"{totals['unchanged'] + totals['absent_zero']}, не прошло {totals['failed']}; "
            f"выгрузка {snap.rows_data} строк, размеров в WB {known}"
        )
        self.log.info("PASS_%s %s", report.status.upper(), report.message)

    async def _send_warehouse_plan(
        self,
        report: PassReport,
        target: WarehouseTarget,
        plan: Plan,
        snapshot: dict[tuple[int, int], int],
        force_full: bool,
    ) -> dict:
        """Дельта + отправка + очередь повторов для одного склада. Возвращает его счётчики."""
        wh_id = int(target.warehouse_id)
        # 6. Дельта: читаем остатки WB этого склада и шлём только расхождения
        current, read_ok, read_issue = await self.read_current(wh_id, list(plan.desired))
        if read_issue:
            # Сбой чтения обязан быть виден в отчёте и на странице: без него проход выглядит
            # успешным, хотя дельта сверяется с локальным снимком, а не с реальностью склада.
            report.issues.append(read_issue.as_dict())
        stocks_read = 0 if read_issue else len(current)
        # Пустой склад — это успешное чтение: сверяемся с пустотой, а не с локальным снимком.
        # Снимок подставляется только когда чтение реально упало (тогда в отчёт идёт
        # STOCKS_READ_FAILED). Иначе один склад затирал бы остатки другого.
        if force_full:
            baseline: dict[int, int] = {}
        elif read_ok:
            baseline = current
        else:
            baseline = self.store.snapshot_for(wh_id)

        changes: list[tuple[int, int, str]] = []
        unchanged = 0
        absent_zero = 0
        for cid, amt in plan.desired.items():
            have = baseline.get(cid)
            if have is None:
                if amt == 0:
                    absent_zero += 1  # записи на складе нет — обнулять нечего
                    continue
                changes.append((cid, amt, plan.sku_of.get(cid, "")))
            elif have == amt:
                unchanged += 1
            else:
                changes.append((cid, amt, plan.sku_of.get(cid, "")))

        # Не прошедшее в прошлых проходах на ЭТОМ складе повторяем обязательно
        # (требование «повторять, пока не пройдёт»)
        chosen = {cid for cid, _, _ in changes}
        for row in self.store.pending_all(wh_id):
            cid = int(row["chrt_id"])
            if cid in plan.desired and cid not in chosen:
                changes.append((cid, plan.desired[cid], plan.sku_of.get(cid, "")))
                chosen.add(cid)

        # 7. Отправка батчами (бюджет запросов — общий на проход)
        ok_ids, failed = await self.apply_changes(wh_id, changes)
        for f in failed:
            f["warehouse_id"] = wh_id
            f["warehouse_name"] = target.warehouse_name
        report.errors.extend(failed)
        self.store.pending_settle(wh_id, ok_ids, failed)

        # 8. Снимок переданного (пригодится, если чтение остатков WB в следующем проходе упадёт)
        for cid in ok_ids:
            snapshot[(wh_id, int(cid))] = int(plan.desired[int(cid)])
        self.store.save_snapshot(snapshot)

        for f in failed[:200]:
            self.log.error(
                "ОБНОВЛЕНИЕ НЕ ПРОШЛО склад=%s chrtId=%s баркод=%s остаток=%s попыток=%s HTTP=%s код=%s: %s",
                wh_id, f["chrt_id"], f["sku"], f["amount"], f["attempts"], f["status"], f["code"], f["error"],
            )

        counters = {
            "warehouse_id": wh_id,
            "warehouse_name": target.warehouse_name,
            "export_warehouse": target.export_name,
            "mode": plan.mode,
            "desired": len(plan.desired),
            "planned": len(changes),
            "unchanged": unchanged,
            "absent_zero": absent_zero,
            "updated": len(ok_ids),
            "failed": len(failed),
            "stocks_read": stocks_read,
            "unknown_barcodes": len(plan.unknown_barcodes),
            "pending_left": self.store.pending_count(wh_id),
        }
        self.log.info("WAREHOUSE_PASS склад=%s %s", wh_id, counters)
        return counters

    def _persist(self, report: PassReport) -> None:
        """Сохраняет итог прохода в SQLite (история для страницы мониторинга)."""
        start = getattr(self, "_stats_start", {}) or {}
        for key in ("requests", "retries", "rate_limited", "errors"):
            report.counters[key] = self.client.stats.get(key, 0) - start.get(key, 0)
        issues_json, issues_cut = trim_issues(report.issues)
        errors_json, errors_cut = trim_issues(report.errors)
        if issues_cut or errors_cut:
            report.counters["lists_truncated"] = 1
        c = report.counters
        self.store.finish_run(
            report.run_id,
            status=report.status,
            message=report.message[:1500],
            mode=report.mode,
            trigger=report.trigger,
            file_exists=c.get("file_exists"),
            file_empty=c.get("file_empty"),
            file_size=c.get("file_size"),
            file_sha=c.get("file_sha"),
            rows_total=c.get("csv_rows"),
            rows_data=c.get("csv_rows"),
            csv_items=c.get("csv_positions"),
            chrt_known=c.get("catalog"),
            planned=c.get("planned"),
            sent=c.get("planned"),
            updated=c.get("updated"),
            unchanged=(c.get("unchanged", 0) + c.get("absent_zero", 0)),
            failed=c.get("failed"),
            duration_ms=report.duration_ms,
            issues=issues_json,
            errors=errors_json,
        )


    # ---------------- действия оператора и состояние ----------------
    def status_snapshot(self) -> dict:
        """Один снимок всего, что нужно странице мониторинга."""
        state = self.state
        return {
            "running": state["running"],
            "passes": state["passes"],
            "pass_started_at": state["pass_started_at"],
            "next_run_at": state.get("next_run_at", ""),
            "gate": state.get("gate"),
            "last_report": state.get("last_report"),
            "latest_run": self.store.latest_run(),
            "store_stats": self.store.stats(),
            "client": self.client.rate_snapshot(),
            "settings": self.s.public_dict(),
            "warehouse_confirmed": self.store.kv_get("warehouse_confirmed"),
            "warehouses_confirmed": self.store.confirmed_warehouses(),
            "warehouse_links": self.store.warehouse_links(),
            "supply_plan": state.get("supply_plan"),
            "reset_confirmed": self.store.kv_get("reset_confirmed"),
            "pending": self.store.pending_all()[:200],
            "runs": self.store.runs(15),
        }

    async def run_now(self, force_full: bool = False):
        """Ручной проход (кнопка «Прогнать сейчас» и режим --once)."""
        return await self.run_pass("manual", force_full=force_full)

    async def _warehouse_name(self, warehouse_id: int) -> str:
        try:
            for w in await self.client.get_warehouses():
                if int(w.get("id", 0)) == int(warehouse_id):
                    return w.get("name", "")
        except WBError as exc:
            self.log.warning("WAREHOUSE_LOOKUP_FAILED %s", exc.short())
        return ""

    async def confirm_warehouse(self, warehouse_id: int, by: str = "ui") -> dict:
        """Подтверждает склад как объект обновления и сразу делает проход.

        Нужно, когда автоматического сопоставления по имени мало: подтверждение хранится в
        SQLite и переживает рестарт процесса.
        """
        name = await self._warehouse_name(warehouse_id)
        self.store.confirm_warehouse(int(warehouse_id), name, by=by)
        self.log.info("WAREHOUSE_CONFIRMED id=%s (%s) источником %s", warehouse_id, name, by)
        return (await self.run_pass("manual")).as_dict()

    async def link_export_warehouse(self, export_name: str, warehouse_id: int, by: str = "ui") -> dict:
        """Привязывает имя склада из колонки «склад» выгрузки к складу WB и сразу прогоняет.

        Это то, что нужно, когда складская программа называет склад короче кабинета
        («Люберцы» против «Склад Люберцы») и сопоставления по имени мало: связка
        сохраняется в БД и применяется во всех следующих проходах.
        """
        key = normalize_warehouse_name(export_name)
        name = await self._warehouse_name(warehouse_id)
        self.store.link_warehouse(key, int(warehouse_id))
        self.store.confirm_warehouse(int(warehouse_id), name, by=f"link:{by}")
        self.log.info(
            "WAREHOUSE_LINKED выгрузка=%s (ключ %s) -> склад WB %s id=%s источником %s",
            export_name, key, name, warehouse_id, by,
        )
        return (await self.run_pass("manual")).as_dict()

    async def confirm_reset(self) -> dict:
        """Подтверждает обнуление склада, если сервис остановился и ждёт разрешения."""
        gate = self.state.get("gate") or {}
        signature = gate.get("signature")
        if not signature:
            return {"error": "Нет сценария, который ждёт подтверждения", "status": self.state.get("gate")}
        self.store.kv_set(
            "reset_confirmed",
            {"signature": signature, "at": now_iso(), "by": "ui", "warehouse_id": gate.get("warehouse_id")},
        )
        self.log.warning("RESET_CONFIRMED оператором подпись=%s", signature)
        return (await self.run_pass("manual")).as_dict()

    async def build_supply(self, create: bool = False) -> dict:
        """Сборка заданий по маркированным товарам в поставку (Честный знак).

        По умолчанию поставку в WB НЕ создаёт: возвращает план и лист ожидания. При create=True
        сначала делается read-only проверка доступности маршрутов поставок — на учебном стенде
        их нет (`/api/v3/supplies` разрешает только POST, а `/api/v3/supplies/{id}` и его
        подмаршруты отдают 404), поэтому запись честно блокируется и фиксируется в отчёте.
        """
        async with self.lock:
            snap = read_csv_file(self.s.stocks_csv_path, self.s.max_amount)
            if not snap.usable:
                return {"error": snap.error or "Выгрузка пуста: строить план поставки не по чему", "counters": {}}
            catalog = await self.ensure_catalog()
            targets, _warehouses, unresolved, message = await self.resolve_warehouses(snap)
            if not targets or unresolved:
                return {"error": message, "unresolved": unresolved, "counters": {}}
            plan = build_supply_plan(self.s, catalog, snap, targets)
            if create and plan.assignments:
                routes = await self.client.probe_supply_routes()
                if not routes.get("can_create") or not routes.get("can_set_codes"):
                    plan.dry_run = True
                    plan.issues.append(
                        Issue(
                            "MARKING_SUPPLY_NOT_CREATED",
                            "Методы поставок недоступны в этом контуре, поставка не создавалась: "
                            f"{routes}. План отдан на чтение.",
                        )
                    )
                else:
                    plan.supply_id = await self._create_supply(plan)
                    plan.dry_run = False
            elif create:
                plan.dry_run = True
                plan.issues.append(
                    Issue("MARKING_SUPPLY_NOT_CREATED", "Создавать нечего: заданий с полным покрытием кодами нет")
                )
            self.state["supply_plan"] = plan.as_dict()
            return plan.as_dict()

    async def _create_supply(self, plan) -> str:
        """Создаёт поставку, закладывает товары и передаёт коды маркировки (боевой контур)."""
        supply_id = ""
        by_warehouse: dict[int, list] = {}
        for a in plan.assignments:
            by_warehouse.setdefault(int(a.warehouse_id), []).append(a)
        for wh_id, items in by_warehouse.items():
            codes = [code for a in items for code in a.codes]
            created = await self.client.create_supply(wh_id, codes=codes)
            supply_id = supply_id or created
            wares = [{"scId": int(a.chrt_id), "assignId": a.assignement_id} for a in items if a.assignement_id]
            if wares:
                await self.client.add_supply_wares(supply_id, wares)
            await self.client.set_supply_codes(supply_id, items)
            self.log.info(
                "SUPPLY_CREATED id=%s склад=%s заданий=%d кодов=%d",
                supply_id, wh_id, len(items), len(codes),
            )
        return supply_id


class Scheduler:
    """Планировщик: проход раз в SYNC_INTERVAL_SECONDS, без наложений друг на друга.

    Отсчёт идёт от начала прохода: если проход длиннее интервала, следующий стартует сразу,
    но очереди из прогонов не возникает (run_pass стоит на mutex).
    """

    def __init__(self, service: SyncService, logger):
        self.service = service
        self.log = logger
        self.stop_event = asyncio.Event()
        self.task: asyncio.Task | None = None

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.stop_event.clear()
            self.task = asyncio.create_task(self.loop(), name="wb-stocks-sync-loop")
            self.log.info("SCHEDULER_STARTED интервал=%.0fс", self.service.s.sync_interval)

    async def stop(self) -> None:
        self.stop_event.set()
        if self.task is not None:
            try:
                await asyncio.wait_for(self.task, timeout=30)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self.task.cancel()
            self.task = None

    async def loop(self) -> None:
        interval = self.service.s.sync_interval
        while not self.stop_event.is_set():
            began = time.monotonic()
            try:
                report = await self.service.run_pass("timer")
                if report.status in (STATUS_ERROR, STATUS_WAIT_WAREHOUSE, STATUS_WAIT_RESET):
                    self.log.warning("ПЛАНОВЫЙ_ПРОХОД %s: %s", report.status, report.message)
                else:
                    self.log.info("ПЛАНОВЫЙ_ПРОХОД %s за %d мс", report.status, report.duration_ms)
            except Exception:  # noqa: BLE001 - цикл живёт дальше при любой аварии
                self.log.exception("ПЛАНОВЫЙ_ПРОХОД_УПАЛ")
            self.service.state["next_run_at"] = (
                datetime.fromtimestamp(time.time() + interval, tz=timezone.utc)
                .astimezone()
                .isoformat(timespec="seconds")
            )
            delay = max(0.5, interval - (time.monotonic() - began))
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=delay)
                return
            except asyncio.TimeoutError:
                continue






