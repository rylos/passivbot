#!/usr/bin/env python3
"""Notifica Telegram sui trade di ry-hl e ry-bybit (Claude RyLoS Bot).

Nato come hl_report.py per il solo ry-hl; rinominato trade_report.py il
2026-09-15 quando ormai serviva entrambe le istanze.

Nato come report a orari fissi per le ferie (15-27 agosto 2026); dal 27/08 e'
event-driven, perche' due messaggi al giorno che dicono sempre la stessa cosa
si smettono di leggere. Ora parla solo quando **cambia lo stato della
posizione**: apertura e chiusura. I gradini intermedi della griglia non
generano messaggi — finirebbero per essere il grosso del traffico — ma vengono
contati e riassunti alla chiusura.

Sola lettura: non riavvia e non tocca il bot. Il guasto resta compito del
watchdog (`watchdog.py`, cron ogni 10 min, con healthchecks come dead man
switch); questo file si occupa solo di raccontare i trade.
"""
from __future__ import annotations

import glob
from datetime import datetime, timedelta, timezone
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

# Istanza dal primo argomento (`trade_report.py bybit`); default "hl" per non
# toccare il cron storico. Stato separato per istanza.
PROFILES = {
    "hl": dict(name="ry-hl", logdir="/opt/passivbot-hl/logs", config="config_hl_4rsi.json", fills="/opt/passivbot-hl/caches/fill_events/hyperliquid/hyperliquid_vault", monitor="/opt/passivbot-hl/monitor/hyperliquid/hyperliquid_vault", state="trades_state.json", ccy="USDC", group=True, maker_fee=0.00015),
    "bybit": dict(name="ry-bybit", logdir="/opt/passivbot-bybit/logs", config="config_bybit_4rsi.json", fills="/opt/passivbot-bybit/caches/fill_events/bybit/bybit_02", monitor="/opt/passivbot-bybit/monitor/bybit/bybit_02", state="trades_state_bybit.json", ccy="USDT", group=False, maker_fee=0.0002),
}
INSTANCE = sys.argv[1] if len(sys.argv) > 1 else "hl"
P = PROFILES[INSTANCE]
NAME = P["name"]
CCY = P["ccy"]
MAKER_FEE = P["maker_fee"]
# Coin letto dalla config live (approved_coins.long[0]): cambiare coin sul bot
# (es. HYPE -> POPCAT del 25/09) non richiede di toccare questo script.
try:
    COIN = json.load(open(Path(P["logdir"]).parent / "configs/live" / P["config"]))["live"]["approved_coins"]["long"][0]
except Exception:
    COIN = "HYPE"


def _exec_kind(qty_maker: float, qty_taker: float) -> str:
    """Come sono state eseguite le vendite della posizione: limit (maker),
    market (taker) o miste, con la quota per quantita'."""
    tot = qty_maker + qty_taker
    if tot <= 0:
        return ""
    if qty_taker <= tot * 1e-6:
        return "limit (maker)"
    if qty_maker <= tot * 1e-6:
        return "market (taker)"
    return f"misto: {qty_maker / tot * 100:.0f}% limit, {qty_taker / tot * 100:.0f}% market"


def rome(day: str, hhmm: str) -> str:
    """Il log e' in UTC; Marco legge in Europe/Rome (07/09: il messaggio
    diceva 23:15 per un fill delle 01:15)."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    dt = datetime.strptime(f"{day}T{hhmm}", "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo("Europe/Rome")).strftime("%H:%M")

BASE = Path.home() / "watchdog"
CREDS = BASE / "telegram.json"
STATE = BASE / P["state"]
LOGDIR = Path(P["logdir"])
LOG_GLOB = str(LOGDIR / f"*{P['config']}.log")

# Il wallet si legge dallo stato che il bot riscrive ogni minuto
# (`monitor/.../state.latest.json`, account.balance_raw): dal merge upstream
# del 30/09 le righe [health] bal= e [balance] equity= non ci sono piu'. Alla
# chiusura vale solo uno stato scritto DOPO il fill, altrimenti e' il saldo
# PRE-chiusura (28/08: 12290.05 contro 12521.68 reali) e si riprova al giro dopo.
ROCKET_PCT = 0.005
# Oltre questo numero di eventi in un log nuovo non si rigioca (raffica).
MAX_REPLAY = 10


def _tg(creds: dict, method: str, params: dict) -> dict:
    data = urllib.parse.urlencode({"chat_id": creds["chat_id"], **params}).encode()
    url = "https://api.telegram.org/bot" + creds["token"] + "/" + method
    with urllib.request.urlopen(url, data=data, timeout=30) as r:
        return json.loads(r.read() or b"{}")


# Destinatari, tutti con Claude RyLoS Bot (telegram.json): "private" = Marco,
# "group" = gruppo RyLoS-Trading (solo ry-hl, richiesto da Marco il 10/09).
# Il 21/11 il gruppo passava ancora da @freqtradehl_bot (telegram_rylos_group.json,
# 401 Unauthorized): mai il bot di freqtrade.
TARGET_CHAT = {"private": "chat_id", "group": "group_chat_id"}
# nomi salvati nello stato prima del 21/11 per i messaggi da riscrivere
LEGACY_TARGET = {"telegram.json": "private"}


def _targets() -> list:
    return ["private"] + (["group"] if P.get("group") else [])


def _creds(target: str) -> dict:
    c = json.loads(CREDS.read_text())
    return {"token": c["token"], "chat_id": c[TARGET_CHAT[target]]}


def send(text: str) -> list:
    """Manda a tutti i destinatari; ritorna [[file credenziali, message_id]]."""
    sent = []
    for target in _targets():
        try:
            res = _tg(_creds(target), "sendMessage", {"text": text, "parse_mode": "HTML"})
            mid = (res.get("result") or {}).get("message_id")
            if mid is not None:
                sent.append([target, mid])
        except Exception as e:  # noqa: BLE001
            print(f"send fallito su {target}: {e}", file=sys.stderr)
    return sent


def edit(msgs: list, text: str) -> None:
    """Riscrive i messaggi gia' mandati (avanzamento del fill di un ordine)."""
    for name, mid in msgs or []:
        target = LEGACY_TARGET.get(name, name)
        if target not in TARGET_CHAT:
            continue  # messaggio del vecchio bot del gruppo: non si riscrive
        try:
            _tg(_creds(target), "editMessageText",
                {"message_id": mid, "text": text, "parse_mode": "HTML"})
        except Exception as e:  # noqa: BLE001
            if "not modified" not in str(e):
                print(f"edit fallito su {name}: {e}", file=sys.stderr)


def bot_alive() -> bool:
    r = subprocess.run(
        ["pgrep", "-f", r"python src/main\.py configs/live/" + re.escape(P["config"])],
        capture_output=True,
        text=True,
    )
    return bool(r.stdout.strip())


def current_log() -> str | None:
    files = glob.glob(LOG_GLOB)
    return max(files, key=os.path.getmtime) if files else None


def current_wallet() -> tuple:
    """(saldo, istante UTC naive della scrittura) dallo stato del bot."""
    try:
        path = Path(P["monitor"]) / "state.latest.json"
        bal = float(json.loads(path.read_text())["account"]["balance_raw"])
        at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).replace(tzinfo=None)
        return bal, at
    except Exception:  # noqa: BLE001
        return None, None


def load_fills(days: int = 3) -> list:
    """Fill degli ultimi `days` giorni UTC dalla cache del bot, in ordine."""
    out = []
    today = datetime.now(timezone.utc).date()
    for i in range(days - 1, -1, -1):
        path = Path(P["fills"]) / f"{today - timedelta(days=i)}.json"
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        out += [fl for fl in data if str(fl.get("symbol", "")).startswith(COIN + "/")
                and str(fl.get("position_side", "long")) == "long"]
    return sorted(out, key=_fill_order)


def _fill_order(fl: dict) -> tuple:
    """Ordine dei fill: per orario e, a parita' di millisecondo, nell'ordine in
    cui l'exchange li ha eseguiti, ricostruito dalla posizione PRIMA del fill
    (riduzioni dalla piu' grande, aumenti dalla piu' piccola). Ordinarli per id
    metteva il pezzo che chiude prima di quello che riduce: il 03/10 01:06 su HL
    (IOC in due pezzi) "chiusa" con 48,13 invece di 71,96 HYPE e un falso
    "uscita ferma al 33%" dopo la chiusura."""
    qty = float(fl.get("qty") or 0.0)
    before = None
    for raw in fl.get("raw") or []:
        info = ((raw or {}).get("data") or {}).get("info") or {}
        if "startPosition" in info:
            try:
                before = abs(float(info["startPosition"]))
            except (TypeError, ValueError):
                before = None
            break
    if before is None:
        before = abs(float(fl.get("psize") or 0.0) - qty)
    return (fl["datetime"], before if qty > 0 else -before, str(fl["id"]))


# Un ordine di ingresso puo' essere eseguito a piu' pezzi (fill parziali).
# L'avviso parte al primo pezzo con la % eseguita dell'ordine e lo stesso
# messaggio viene modificato a ogni pezzo successivo fino al 100% (Marco,
# 02/10). Quantita' dell'ordine: Bybit la scrive nel fill (orderQty); per HL
# si prende dall'ultima riga "[order] post" del log con stesso tipo e prezzo.
POST_RE = re.compile(r"(buy|sell) (long|short) ([\d.]+)@([\d.]+) (\S+)")
LOWERED_RE = re.compile(r"maker entry lowered on fresh book \S+ \| ([\d.]+) -> ([\d.]+)")


def _order_qty_raw(fl: dict) -> float | None:
    for raw in fl.get("raw") or []:
        info = ((raw or {}).get("data") or {}).get("info") or {}
        if "orderQty" in info:
            try:
                return float(info["orderQty"])
            except (TypeError, ValueError):
                return None
    return None


def _raw_after_size(fl: dict) -> float | None:
    """HL: posizione dopo il fill dai dati dell'exchange (startPosition + sz),
    esatta anche quando la psize della cache non e' ancora ricalcolata."""
    for raw in fl.get("raw") or []:
        info = ((raw or {}).get("data") or {}).get("info") or {}
        if "startPosition" in info and "sz" in info and info.get("side") in ("A", "B"):
            try:
                start, sz = float(info["startPosition"]), float(info["sz"])
            except (TypeError, ValueError):
                return None
            return abs(start + (sz if info["side"] == "B" else -sz))
    return None


EXIT_STALL_MIN = 10


def _it(x: float, dec: int) -> str:
    """Numero all'italiana: punto per le migliaia, virgola per i decimali."""
    return f"{x:,.{dec}f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _q(x: float) -> str:  # quantita' del coin
    return _it(x, 2)


def _m(x: float, dec: int = 0) -> str:  # controvalore in USDT/USDC
    return _it(x, dec)


def _s(x: float) -> str:  # PnL col segno
    return ("+" if x >= 0 else "-") + _it(abs(x), 2)


def _px(p: float) -> str:  # prezzo: 5 cifre significative, almeno 2 decimali
    import math
    dec = max(2, 4 - int(math.floor(math.log10(abs(p))))) if p else 2
    txt = f"{p:.{dec}f}"
    while txt.endswith("0") and len(txt.split(".")[1]) > 2:
        txt = txt[:-1]
    ip, fp = txt.split(".")
    return _it(float(ip), 0) + "," + fp


def _bar(frac: float) -> str:
    frac = max(0.0, min(frac, 1.0))
    n = int(round(frac * 10))
    return "▰" * n + "▱" * (10 - n) + f" {frac * 100:.0f}%"


def _dur(start: str, end: str) -> str:
    try:
        sec = (datetime.strptime(end, "%Y-%m-%dT%H:%M:%S") - datetime.strptime(start, "%Y-%m-%dT%H:%M:%S")).total_seconds()
    except (TypeError, ValueError):
        return "?"
    m = int(sec // 60)
    d, h, mm = m // 1440, (m % 1440) // 60, m % 60
    return f"{d}g {h}h" if d else (f"{h}h {mm}m" if h else f"{mm}m")


def _order_cancelled_log(lines: list, pb_type: str, price: float, after: str) -> bool:
    """True se dopo `after` il bot ha cancellato l'ordine (stesso tipo e prezzo)."""
    for ln in lines:
        if ln[:19] <= after or "[order] cancel" not in ln or pb_type not in ln:
            continue
        for m in POST_RE.finditer(ln):
            if m.group(5) == pb_type and abs(float(m.group(4)) - price) <= 1e-9 * max(price, 1.0):
                return True
    return False


def _order_qty_log(lines: list, pb_type: str, price: float, ts: str, since: str = "") -> float | None:
    """Quantita' dall'ultima riga "post" con stesso tipo e prezzo fra `since`
    (chiusura precedente: un ordine di ingresso non puo' essere piu' vecchio)
    e il fill."""
    def same(a: float, b: float) -> bool:
        return abs(a - b) <= 1e-9 * max(b, 1.0)

    qty, last = None, {}  # last: prezzo postato -> quantita' (ultimo post del tipo)
    for ln in lines:
        if not ln[:4].isdigit():
            continue  # riga senza orario (es. tagliata o traceback): non ferma la ricerca
        if ln[:19] > ts:
            break
        if ln[:19] < since or "[order]" not in ln:
            continue
        # HL: entrata postata al prezzo della strategia e abbassata ad ask-tick
        # sul book appena letto ("maker entry lowered on fresh book HYPE |
        # 86.659 -> 86.644"): il fill arriva al prezzo abbassato.
        m = LOWERED_RE.search(ln)
        if m:
            old, new = float(m.group(1)), float(m.group(2))
            q = next((v for k, v in last.items() if same(k, old)), None)
            if q is not None and same(new, price):
                qty = q
            continue
        if " post " not in ln or pb_type not in ln:
            continue
        for m in POST_RE.finditer(ln):
            if m.group(5) == pb_type:
                last[float(m.group(4))] = float(m.group(3))
                if same(float(m.group(4)), price):
                    qty = float(m.group(3))
    return qty


def load_state() -> dict:
    if STATE.exists():
        try:
            return json.loads(STATE.read_text())
        except json.JSONDecodeError:
            pass
    return {}


def main() -> None:
    path = current_log()
    if path is None:
        return
    state = load_state()

    # Bastano gli ultimi MB: il log cresce ~300 KB/giorno e qui interessa
    # solo cosa e' successo dall'ultimo giro.
    with open(path, "rb") as f:
        start = max(0, os.path.getsize(path) - 2_000_000)
        f.seek(start)
        lines = f.read().decode(errors="replace").splitlines()
    if start and lines:
        lines = lines[1:]  # riga tagliata a meta' dal seek

    # Eventi dalla cache dei fill del bot (`caches/fill_events/...`): ogni
    # fill porta la posizione DOPO il fill (psize/pprice), pnl e fee. Fino al
    # 30/09 si leggevano le righe "[pos] new/added/reduced/closed" del log, che
    # il merge upstream di quel giorno (84cae05ab) ha tolto: da allora nessun
    # messaggio partiva (aperture e chiusure del 30/09 e del 01/10 perse).
    fills = load_fills()
    events = []
    for fl in fills:
        qty, psize = float(fl["qty"]), float(fl.get("psize") or 0.0)
        raw_size = _raw_after_size(fl)
        if raw_size is not None:
            psize = raw_size
        if qty > 0:
            kind = "new" if abs(psize - qty) < 1e-9 else "added"
        else:
            kind = "closed" if abs(psize) < 1e-9 else "reduced"
        ts = fl["datetime"][:19]
        events.append(
            {
                "key": f"{ts}|{fl['id']}",
                "ts": ts,
                "day": ts[:10],
                "time": ts[11:16],
                "kind": kind,
                "size": psize,
                "price": float(fl.get("pprice") or fl["price"]),
                "order": str(fl.get("client_order_id") or ""),
                "filled": abs(qty),
                "fill_price": float(fl["price"]),
                "value": abs(qty) * float(fl["price"]),
                "pnl": float(fl.get("pnl") or 0.0),
                "pb_type": str(fl.get("pb_order_type") or ""),
                "order_qty": _order_qty_raw(fl),
            }
        )
    if not events:
        return

    last_key = state.get("last_key")
    # Primo giro dopo l'installazione: registra il presente senza inondare
    # la chat con lo storico.
    if last_key is None:
        state["last_key"] = events[-1]["key"]
        state["steps"] = 0
        STATE.write_text(json.dumps(state))
        return

    known = {e["key"] for e in events}
    if last_key in known:
        idx = next(i for i, e in enumerate(events) if e["key"] == last_key)
        fresh = events[idx + 1 :]
    elif (
        events[0]["key"].split("|")[0] > last_key.split("|")[0]
        and len(events) <= MAX_REPLAY
    ):
        # Log nuovo dopo un riavvio del bot: last_key sta nel file vecchio e
        # tutti gli eventi qui sono successivi. Il silenzio perdeva il primo
        # trade dopo ogni riavvio (15/09: aperture delle 00:35 mai notificate
        # su entrambi i bot). Pochi eventi, tutti nuovi: si mandano.
        fresh = events
    else:
        # last_key fuori dal buffer (log ruotato, o script fermo abbastanza a
        # lungo da farlo scorrere via). Rigiocare tutto manderebbe una raffica
        # di messaggi su trade vecchi: mi risincronizzo in silenzio, che e' il
        # comportamento sicuro. Il rischio e' perdere la notifica di un trade,
        # non inondare la chat — e i trade restano nel log.
        state["last_key"] = events[-1]["key"]
        state["steps"] = 0
        STATE.write_text(json.dumps(state))
        return

    # Ordini eseguiti a pezzi (fill parziali, es. Bybit 02/10 17:25: 0,78 +
    # 7,29 dello stesso entry_initial). Ogni ordine di ingresso e' UN avviso
    # (apertura o gradino) che parte al primo pezzo con la % eseguita e viene
    # modificato a ogni pezzo successivo fino al 100%, anche se i pezzi di
    # ordini diversi si alternano o arrivano in giri diversi (Marco, 02/10).
    # I pezzi consecutivi dello stesso ordine nello stesso giro si uniscono.
    merged = []
    for ev in fresh:
        prev = merged[-1] if merged else None
        if (
            prev is not None
            and ev["order"]
            and ev["order"] == prev["order"]
            and ev["kind"] in ("new", "added")
            and prev["kind"] in ("new", "added")
        ):
            prev.update(key=ev["key"], ts=ev["ts"], day=ev["day"], time=ev["time"],
                        size=ev["size"], price=ev["price"],
                        filled=prev["filled"] + ev["filled"],
                        order_qty=prev["order_qty"] or ev["order_qty"])
        elif (
            prev is not None
            and ev["kind"] in ("reduced", "closed")
            and prev["kind"] == "reduced"
        ):
            # pezzi di uscita consecutivi nello stesso giro: un solo evento
            prev.update(key=ev["key"], ts=ev["ts"], day=ev["day"], time=ev["time"],
                        size=ev["size"], kind=ev["kind"],
                        value=prev["value"] + ev["value"],
                        pnl=prev["pnl"] + ev["pnl"],
                        filled=prev["filled"] + ev["filled"])
        else:
            merged.append(dict(ev))
    fresh = merged
    # Ingresso con la posizione ancora a zero nella cache (psize non ancora
    # ricalcolata dal bot): si riprende al giro dopo, al massimo per 10 min.
    for i, ev in enumerate(fresh):
        if ev["kind"] in ("new", "added") and ev["size"] <= 0.0:
            age = (datetime.now(timezone.utc).replace(tzinfo=None)
                   - datetime.strptime(ev["ts"], "%Y-%m-%dT%H:%M:%S")).total_seconds()
            if age < 600:
                fresh = fresh[:i]
                break
    for ev in fresh:
        if ev["kind"] in ("new", "added") and ev["order_qty"] is None:
            since = max((e["ts"] for e in events if e["kind"] == "closed" and e["ts"] <= ev["ts"]), default="")
            ev["order_qty"] = _order_qty_log(lines, ev["pb_type"], ev["fill_price"], ev["ts"], since)
    # ordini di ingresso della posizione aperta: {client_order_id: avviso}
    orders = state.get("orders") or {}
    # uscita in corso (Marco, 02/10: come per gli ingressi, un avviso al primo
    # pezzo con la % venduta, modificato a ogni pezzo e, a posizione chiusa,
    # trasformato nel messaggio finale col PnL)
    exit_ = state.get("exit") or {}

    def exit_text(x: dict, ev: dict) -> str:
        x["snap"] = {k: ev[k] for k in ("size", "day", "time")}
        x["last_ts"] = ev.get("ts", x.get("last_ts", ""))
        if ev.get("filled"):
            x["last_price"] = ev["value"] / ev["filled"]
        avg = x["value"] / x["sold"] if x["sold"] > 0 else 0.0
        rest = ev["size"]
        # Solo l'uscita 4RSI (close_panic) "e' in uscita" e puo' fermarsi a meta'.
        # Una vendita della griglia di chiusura e' una presa di profitto parziale:
        # la posizione resta aperta e aspetta il segnale di uscita (Marco, 05/12).
        src = x.get("src", "panic")
        note = []
        if src == "grid":
            what = "VENDITA PARZIALE (griglia)"
            note = ["Resta in posizione: attende il segnale di uscita 4RSI"]
        elif src == "manual":
            what = "RIDUZIONE A MANO"
        else:
            what = "IN USCITA"
        if x.get("ended"):
            head = f"📈 <b>{NAME} · {'USCITA PARZIALE' if src == 'panic' else what}</b> (poi nuovo ingresso)"
            note = []
        elif x.get("stalled") and src == "panic":
            head = f"⏸️ <b>{NAME} · USCITA FERMA</b> da {EXIT_STALL_MIN} min"
        else:
            head = f"📈 <b>{NAME} · {what}</b>"
        return "\n".join([
            head,
            f"Venduti {_q(x['sold'])} / {_q(x['start'])} {COIN} @ {_px(avg)}",
            f"{_m(x['value'])} / {_m(x['value'] + rest * x.get('last_price', avg))} {CCY}",
            f"{_bar(x['sold'] / x['start'] if x['start'] > 0 else 0.0)}"
            f" · resta {_q(rest)} {COIN} ({_m(rest * x.get('last_price', avg))} {CCY})",
            f"Guadagno finora: {_s(x.get('pnl', 0.0))} {CCY}",
            *note,
            rome(ev["day"], ev["time"]),
        ])

    def _src(pb_type: str) -> str:
        if pb_type.startswith("close_panic"):
            return "panic"
        if pb_type.startswith("close_grid"):
            return "grid"
        return "manual" if pb_type == "unknown" else "panic"

    def inc_text(o: dict, ev: dict) -> str:
        o["snap"] = {k: ev[k] for k in ("size", "price", "day", "time")}
        o["last_ts"] = ev.get("ts", o.get("last_ts", ""))
        if o.get("order_qty") and o["filled"] > o["order_qty"] * 1.0001:
            o["order_qty"] = None  # riga "post" di un altro ordine: niente %
        oq, filled, px = o.get("order_qty"), o["filled"], o.get("fill_price") or ev["price"]
        done = ""
        if oq and o.get("done") and filled < oq * 0.9999:
            done = f" · ordine {o['done']}"  # tolto dal bot prima del 100%
        complete = not oq or filled >= oq * 0.9999
        if complete:
            qty_line = f"{_q(filled)} @ {_px(px)} · {_m(filled * px)} {CCY}"
        else:
            qty_line = f"{_q(filled)} / {_q(oq)} @ {_px(px)} · {_m(filled * px)} / {_m(oq * px)} {CCY}"
        bar = [f"{_bar(filled / oq)}{done}"] if oq else []
        when = rome(ev["day"], ev["time"])
        if o["label"] == "aperta":
            wallet = o.get("wallet")
            tail = f"Wallet {_m(wallet, 2)} {CCY} · {when}" if wallet else when
            return "\n".join([f"📉 <b>{NAME} · APERTA</b>", f"{COIN} {qty_line}", *bar, tail])
        return "\n".join([
            f"📉 <b>{NAME} · {o['label'].upper()}</b>",
            f"Ordine {qty_line}",
            *bar,
            f"Posizione {_q(ev['size'])} {COIN} @ {_px(ev['price'])} · {_m(ev['size'] * ev['price'])} {CCY}",
            when,
        ])

    steps = state.get("steps", 0)
    wallet_now, wallet_at = current_wallet()

    opened_at = state.get("opened_at")

    deferred = False
    for ev in fresh:
        if ev["kind"] in ("new", "added") and ev["order"] and ev["order"] in orders:
            # altro pezzo di un ordine gia' notificato: stesso avviso, aggiornato
            o = orders[ev["order"]]
            o["filled"] = o.get("filled", 0.0) + ev["filled"]
            o["order_qty"] = o.get("order_qty") or ev["order_qty"]
            if o["order_qty"] and o["filled"] > o["order_qty"] * 1.0001:
                o["order_qty"] = None  # riga "post" di un altro ordine: niente %
            edit(o.get("msgs"), inc_text(o, ev))
            continue
        if ev["kind"] in ("new", "added"):
            if exit_.get("msgs"):
                # uscita rimasta parziale: il messaggio lo dice, poi si azzera
                exit_["ended"] = True
                edit(exit_["msgs"], exit_text(exit_, exit_["snap"]))
            exit_ = {}  # un ingresso chiude l'episodio di uscita parziale
        if ev["kind"] == "new":
            steps = 1
            opened_at = ev["ts"]
            orders = {}
            # All'apertura il saldo realizzato non cambia: vale l'ultima riga
            # [health]/[balance] prima del fill.
            o = {"filled": ev["filled"], "order_qty": ev["order_qty"], "label": "aperta", "wallet": wallet_now,
                 "pb_type": ev["pb_type"], "fill_price": ev["fill_price"]}
            o["msgs"] = send(inc_text(o, ev))
            if ev["order"]:
                orders[ev["order"]] = o
        elif ev["kind"] == "added":
            # Richiesto da Marco il 10/09: un avviso a ogni gradino in piu',
            # con la posizione aggregata.
            steps += 1
            o = {"filled": ev["filled"], "order_qty": ev["order_qty"], "label": f"gradino {steps}",
                 "pb_type": ev["pb_type"], "fill_price": ev["fill_price"]}
            o["msgs"] = send(inc_text(o, ev))
            if ev["order"]:
                orders[ev["order"]] = o
        elif ev["kind"] == "reduced":
            if not exit_:
                exit_ = {"start": ev["size"] + ev["filled"], "sold": ev["filled"],
                         "value": ev["value"], "pnl": ev["pnl"], "msgs": [],
                         "src": _src(ev["pb_type"])}
                exit_["msgs"] = send(exit_text(exit_, ev))
            else:
                if _src(ev["pb_type"]) == "panic":
                    exit_["src"] = "panic"  # la 4RSI dopo una vendita di griglia
                exit_["sold"] += ev["filled"]
                exit_["value"] += ev["value"]
                exit_["pnl"] = exit_.get("pnl", 0.0) + ev["pnl"]
                exit_.pop("stalled", None)
                edit(exit_["msgs"], exit_text(exit_, ev))
        elif ev["kind"] == "closed":
            # Il PnL della posizione e' la somma dei fill di chiusura da
            # quando e' stata aperta a quando si e' chiusa. Due errori gia'
            # pagati su questa riga:
            #  - scorrere all'indietro "fino a un timestamp minore" sommava
            #    anche le chiusure PRECEDENTI dello stesso giorno: +44,13
            #    dove il fill vero era +25,78 (20/08);
            #  - la finestra di 3 minuti che chiudeva il buco sopra escludeva
            #    pero' le riduzioni intermedie della griglia di chiusura:
            #    +237,81 dove la posizione aveva reso +246,57 (28/08).
            # Finestra della posizione: dall'apertura (stato, o l'ultimo "new"
            # nella cache se lo stato non c'e') alla chiusura, al secondo.
            # PnL e fee dalla cache: esatti, senza aspettare la riga [fill].
            end = ev["ts"]
            start = opened_at or next(
                (e["ts"] for e in reversed(events) if e["kind"] == "new" and e["ts"] <= end), end
            )
            pnl = 0.0
            cost = 0.0
            n_fills = 0
            n_manual = 0
            qty_maker = 0.0
            qty_taker = 0.0
            for fl in fills:
                ts = fl["datetime"][:19]
                if not (start <= ts <= end):
                    continue
                pnl += float(fl.get("fee_paid") or 0.0)  # fee con segno, ingressi compresi
                if float(fl["qty"]) > 0:
                    cost += float(fl["qty"]) * float(fl["price"])  # capitale impegnato
                # anche i fill "unknown": una chiusura fatta a mano sull'exchange
                # (29/09); per un long ogni riduzione ha qty negativa
                if float(fl["qty"]) < 0:
                    pnl += float(fl.get("pnl") or 0.0)
                    n_fills += 1
                    if not str(fl.get("pb_order_type") or "").startswith("close"):
                        n_manual += 1
                    # maker o taker dalla fee reale del fill, stessa regola di
                    # exec_timing (Marco, 21/11: dire se e' uscita limit o market)
                    if abs(float(fl.get("fee_ratio") or 0.0)) <= MAKER_FEE * 1.05:
                        qty_maker += -float(fl["qty"])
                    else:
                        qty_taker += -float(fl["qty"])
            opened_at = None
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            close_at = datetime.strptime(end, "%Y-%m-%dT%H:%M:%S")
            if (wallet_at is None or wallet_at <= close_at) and now <= close_at + timedelta(minutes=5):
                # stato non ancora riscritto dopo il fill: riprovo al giro dopo
                deferred = True
                break
            wallet = wallet_now if wallet_at and wallet_at > close_at else None
            # Missile sopra ROCKET_PCT del wallet (0.5%, scelto da Marco il
            # 2026-09-15 sui cicli reali: ~1 su 8). Soglia relativa, non in
            # valuta, cosi' vale per entrambi i bot e segue il wallet.
            # Richiesto da Marco il 29/09: le chiusure fatte a mano si distinguono
            # (fuori dal confronto live/backtest)
            if n_manual and n_manual == n_fills:
                manual = " · a mano"
            elif n_manual:
                manual = " · in parte a mano"
            else:
                manual = ""
            if pnl < 0:
                icon = "❌"
            elif wallet and pnl >= wallet * ROCKET_PCT:
                icon = "🚀"
            else:
                icon = "✅"
            sold = exit_.get("sold", 0.0) + ev["filled"]
            value = exit_.get("value", 0.0) + ev["value"]
            exit_line = f"Uscita {_q(sold)} {COIN} @ {_px(value / sold)} · {_m(value)} {CCY}" if sold > 0 else "Uscita"
            exec_kind = _exec_kind(qty_maker, qty_taker)
            if exec_kind:
                exit_line += f" · {exec_kind}"
            when = rome(ev["day"], ev["time"])
            pct = f" ({_s(pnl / cost * 100)}%)" if cost > 0 else ""
            final = "\n".join([
                f"{icon} <b>{NAME} · CHIUSA{manual}</b>",
                f"<b>Guadagno posizione: {_s(pnl)} {CCY}{pct}</b>",
                exit_line,
                f"{steps} {'gradino' if steps == 1 else 'gradini'} · durata {_dur(start, end)} · {_bar(1.0)}",
                f"Wallet {_m(wallet, 2)} {CCY} · {when}" if wallet else when,
            ])
            if exit_.get("msgs"):
                edit(exit_["msgs"], final)
                state["last_close"] = exit_["msgs"]
            else:
                state["last_close"] = send(final)  # per poterlo correggere
            # ingressi rimasti a meta' (es. gradino eseguito in parte e
            # cancellato alla chiusura): il loro messaggio resta con la % vera
            for o in orders.values():
                if o.get("order_qty") and o["filled"] < o["order_qty"] * 0.9999 and not o.get("done"):
                    o["done"] = "chiuso"
                    edit(o.get("msgs"), inc_text(o, o["snap"]))
            steps = 0
            orders = {}
            exit_ = {}

    # Ingressi eseguiti in parte e poi tolti dal bot (es. entry_initial
    # ritirato a fine segnale, gradino riprezzato): la riga "[order] cancel"
    # con stesso tipo e prezzo dopo l'ultimo pezzo chiude l'avviso a quella %.
    for o in orders.values():
        if (not o.get("done") and o.get("order_qty") and o.get("snap")
                and o["filled"] < o["order_qty"] * 0.9999
                and _order_cancelled_log(lines, o.get("pb_type", ""), o.get("fill_price", 0.0), o.get("last_ts", ""))):
            o["done"] = "cancellato"
            edit(o.get("msgs"), inc_text(o, o["snap"]))
    # Uscita ferma a meta' (nessun pezzo da EXIT_STALL_MIN minuti e posizione
    # ancora aperta): il messaggio lo dice; se riprende, torna "in uscita".
    if exit_.get("msgs") and "src" not in exit_:
        # stato di prima del 05/12: tipo dell'ultima riduzione dagli eventi, e il
        # messaggio gia' mandato come "uscita ferma" va riscritto se era griglia
        last = next((e for e in reversed(events) if e["kind"] == "reduced" and e["ts"] <= exit_.get("last_ts", "")), None)
        exit_["src"] = _src(last["pb_type"]) if last else "panic"
        if exit_["src"] != "panic" and exit_.get("snap"):
            exit_.pop("stalled", None)
            edit(exit_["msgs"], exit_text(exit_, exit_["snap"]))
        state["exit"] = exit_
        STATE.write_text(json.dumps(state))
    if exit_.get("msgs") and not exit_.get("stalled") and exit_.get("last_ts") and exit_.get("src", "panic") == "panic":
        idle = datetime.now(timezone.utc).replace(tzinfo=None) - datetime.strptime(exit_["last_ts"], "%Y-%m-%dT%H:%M:%S")
        if idle >= timedelta(minutes=EXIT_STALL_MIN):
            exit_["stalled"] = True
            edit(exit_["msgs"], exit_text(exit_, exit_["snap"]))

    if deferred:
        # l'evento "closed" non e' stato processato: il prossimo giro riparte
        # dall'evento precedente (o resta fermo se era il primo)
        i = next(i for i, e in enumerate(fresh) if e["kind"] == "closed" and e["key"] > (state.get("last_key") or ""))
        if i > 0:
            state["last_key"] = fresh[i - 1]["key"]
    elif fresh:
        state["last_key"] = fresh[-1]["key"]
    state["steps"] = steps
    state["opened_at"] = opened_at
    state["orders"] = orders
    state["exit"] = exit_
    state.pop("last_inc_order", None)
    state.pop("inc", None)
    STATE.write_text(json.dumps(state))

    # una volta sola per fermo (il cron gira ogni 2 min), e niente se il fermo
    # e' voluto: ~/watchdog/<bot>_maintenance (stop chiesto da Marco, 05/12 02:38)
    if bot_alive():
        if state.pop("down_alerted", None):
            STATE.write_text(json.dumps(state))
    elif not (BASE / f"{INSTANCE}_maintenance").exists() and not state.get("down_alerted"):
        send(f"🔴 <b>{NAME}: processo assente</b> — se ne occupa il watchdog, ma tienilo d'occhio.")
        state["down_alerted"] = True
        STATE.write_text(json.dumps(state))


if __name__ == "__main__":
    main()
