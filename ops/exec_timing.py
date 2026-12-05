#!/usr/bin/env python3
"""Tempi di esecuzione degli ordini maker 4RSI su ry-hl / ry-bybit.

Per ogni episodio (ingresso iniziale `entry_initial` o uscita 4RSI
`close_panic`) misura, dalla chiusura della candela 5m del segnale:
quando parte il primo ordine, quando arriva il fill completo, quanti
riprezzamenti/amend/rifiuti post-only ci sono stati, lo scarto fra il prezzo
del primo ordine e il prezzo medio del fill, e la fee (maker o no).

Fonti: cache dei fill del bot (orari dell'exchange, psize dopo il fill, fee)
e log del bot (post, amend, rifiuti). Sola lettura.

Uso: exec_timing.py hl|bybit [all|last] [giorni]
  all  -> tutti gli episodi degli ultimi `giorni` (default 3)
  last -> solo l'ultimo episodio completo, preceduto da "chiave|" (per il monitor)
"""
import glob
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PROFILES = {
    "hl": ("/opt/passivbot-hl/logs/*config_hl_4rsi.json.log",
           "/opt/passivbot-hl/caches/fill_events/hyperliquid/hyperliquid_vault", 0.00015),
    "bybit": ("/opt/passivbot-bybit/logs/*config_bybit_4rsi.json.log",
              "/opt/passivbot-bybit/caches/fill_events/bybit/bybit_02", 0.0002),
}
KINDS = {"entry_initial_normal_long": "entrata", "close_panic_long": "uscita 4RSI"}
POST_RE = re.compile(r"\[order\]\s+post \S+ \| (?:buy|sell) long [\d.]+@([\d.]+) (entry_initial_normal_long|close_panic_long)")
# Bybit: l'entrata che toccherebbe l'ask viene abbassata ad ask-tick prima
# dell'invio; il prezzo davvero inviato è quello abbassato
LOWER_RE = re.compile(r"maker entry lowered on fresh book \S+ \| ([\d.]+) -> ([\d.]+)")
REJ_RE = re.compile(r"post-only (entry_initial_normal_long|close_panic_long) rejected")
# HL: l'uscita rifiutata e' ripiazzata subito sul book fresco, senza la riga
# "rejected": ogni ripiazzamento e' un rifiuto in piu'
RETRY_RE = re.compile(r"maker exit re-placed on fresh book")
AMEND_RE = re.compile(r"maker exit amend ")
AMEND_FAIL_RE = re.compile(r"maker exit amend failed")
CAP_RE = re.compile(r"maker exit taker cap \S+ \| (price moved|time cap)")
IOC_RE = re.compile(r"maker exit taker IOC ")
# Bybit rifiuta il post-only che incrocerebbe dopo l'invio, annullandolo
# (EC_PostOnlyWillTakeLiquidity): nel log c'è solo l'annullamento segnalato dal
# websocket. Annullamenti dell'exchange = annullamenti segnalati meno quelli
# chiesti dal bot.
CANCEL_HINT_RE = re.compile(r"cause=cancel_hint events=(\d+) .*statuses=\S*canceled")
BOT_CANCEL_RE = re.compile(r"\[order\] cancel |cancel then IOC")
ROME = ZoneInfo("Europe/Rome")
MAX_GAP = timedelta(minutes=6)  # fra un ordine e il successivo dello stesso episodio
MAX_REST = timedelta(minutes=60)  # ordine rimasto fermo sul book fino al fill


TAKER_MIN = 0.0003  # sopra le fee maker (HL 0.015%, Bybit 0.020%), sotto le taker (0.045%, 0.055%)


def utc(s):
    return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")


def rome(dt, fmt="%H:%M:%S"):
    return dt.replace(tzinfo=timezone.utc).astimezone(ROME).strftime(fmt)


def dur(td):
    s = int(round(td.total_seconds()))
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


def load_fills(fdir, days):
    out = []
    today = datetime.now(timezone.utc).date()
    for i in range(days, -1, -1):
        try:
            out += json.load(open(os.path.join(fdir, f"{today - timedelta(days=i)}.json")))
        except (OSError, ValueError):
            pass
    return sorted(out, key=lambda f: f["datetime"])


def load_log(pattern, since):
    lines = []
    for path in sorted(glob.glob(pattern), key=os.path.getmtime):
        if datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).replace(tzinfo=None) < since:
            continue
        with open(path, errors="replace") as fh:
            lines += [ln for ln in fh if ln[:4] == "2026" or ln[:2] == "20"]
    return lines


def episodes(fills):
    """Gruppi di fill dello stesso tipo che completano l'ordine (entrata: fino
    al primo fill; uscita: fino a posizione zero)."""
    eps, cur = [], []
    for f in fills:
        t = f.get("pb_order_type")
        if t not in KINDS:
            if t:  # griglia, trailing, unstuck...: solo maker sì/no
                # fill parziali dello stesso ordine (stesso tipo, lato e prezzo,
                # a pochi secondi): un solo episodio con la quantità totale
                prev = eps[-1] if eps and eps[-1][0].get("pb_order_type") == t else None
                # Un ordine taker che spazza piu' livelli del book (chiusura a mano
                # a market, 05/12 02:13) da' fill a prezzi diversi nello stesso
                # istante: uno solo. Due ordini maker della griglia eseguiti nello
                # stesso secondo restano due (prezzi diversi, fee maker).
                taker = lambda x: abs(float(x.get("fee_ratio") or 0)) > TAKER_MIN
                if (
                    prev
                    and prev[-1]["side"] == f["side"]
                    and (
                        (
                            abs(float(prev[-1]["price"]) - float(f["price"])) <= 1e-9 * float(f["price"])
                            and utc(f["datetime"]) - utc(prev[-1]["datetime"]) <= timedelta(seconds=30)
                        )
                        or (
                            taker(f)
                            and taker(prev[-1])
                            and prev[-1].get("timestamp") == f.get("timestamp")
                        )
                    )
                ):
                    prev.append(f)
                else:
                    eps.append([f])
            continue
        # fill dello stesso ordine dopo la chiusura (HL: psize 0 gia' sui primi,
        # anche a 14 s dagli ultimi, 03/12 14:55): vanno nell'episodio appena
        # chiuso, non uno per gruppo (02/12 05:36). Un'entrata nel mezzo apre
        # un altro episodio, quindi due uscite distinte non si uniscono.
        if (
            not cur
            and t == "close_panic_long"
            and eps
            and eps[-1][-1].get("pb_order_type") == t
            and utc(f["datetime"]) - utc(eps[-1][-1]["datetime"]) <= timedelta(seconds=60)
        ):
            eps[-1].append(f)
            continue
        if cur and (cur[-1]["pb_order_type"] != t or utc(f["datetime"]) - utc(cur[-1]["datetime"]) > timedelta(minutes=10)):
            eps.append(cur)
            cur = []
        cur.append(f)
        done = abs(float(f.get("psize") or 0)) < 1e-9 if t == "close_panic_long" else True
        if done and t == "close_panic_long":
            eps.append(cur)
            cur = []
    if cur and cur[-1]["pb_order_type"] == "entry_initial_normal_long":
        eps.append(cur)
    return eps


def analyse(ep, lines, maker_fee, venue_cancels=False):
    kind = ep[0]["pb_order_type"]
    if kind not in KINDS:
        f = ep[0]
        fr = max(round(abs(float(x.get("fee_ratio") or 0)), 6) for x in ep)
        maker = fr <= maker_fee * 1.05
        qty = sum(abs(float(x["qty"])) for x in ep)
        px = sum(abs(float(x["qty"])) * float(x["price"]) for x in ep) / qty if qty else float(f["price"])
        key = f"{kind}|{ep[-1]['datetime'][:19]}"
        text = (
            f"{kind} {rome(utc(f['datetime']), '%d/%m %H:%M:%S')} | {f['side']} {qty:g} @ {round(px, 4):g}"
            f"{f' ({len(ep)} fill)' if len(ep) > 1 else ''}"
            f" | fee {fr*100:.3f}% {'maker' if maker else 'NON maker'}"
        )
        return key, text
    end = utc(ep[-1]["datetime"])
    first_fill = utc(ep[0]["datetime"])
    posts = []
    lowered = {}  # istante ordine -> prezzo della strategia prima dell'abbassamento
    for ln in lines:
        m = POST_RE.search(ln)
        if m and m.group(2) == kind:
            t = utc(ln)
            if t <= first_fill + timedelta(seconds=5):
                posts.append((t, float(m.group(1))))
        elif (m := LOWER_RE.search(ln)) and kind == "entry_initial_normal_long" and posts:
            t, p = posts[-1]
            if p == float(m.group(1)) and utc(ln) - t <= timedelta(seconds=5):
                posts[-1] = (t, float(m.group(2)))
                lowered[t] = p
    # risale finché gli ordini sono vicini fra loro: l'inizio dell'episodio
    chain = []
    for t, p in reversed(posts):
        if chain and chain[-1][0] - t > MAX_GAP:
            break
        if not chain and first_fill - t > MAX_REST:
            break
        chain.append((t, p))
    if not chain:
        return None
    chain.reverse()
    first_t, first_p = chain[0]
    signal = first_t.replace(second=0) - timedelta(minutes=first_t.minute % 5)
    win = [ln for ln in lines if signal <= utc(ln) <= end + timedelta(seconds=5)]
    n_rej = sum(1 for ln in win if (m := REJ_RE.search(ln)) and m.group(1) == kind)
    if kind == "close_panic_long":
        n_rej += sum(1 for ln in win if RETRY_RE.search(ln))
    # annullamenti dell'exchange solo da quando l'ordine esiste: prima del primo
    # invio ci sono gli annullamenti del bot su altri ordini (25/11 bybit)
    own = [ln for ln in win if utc(ln) >= first_t]
    n_hint = sum(int(m.group(1)) for ln in own if (m := CANCEL_HINT_RE.search(ln)))
    n_venue = max(0, n_hint - sum(1 for ln in own if BOT_CANCEL_RE.search(ln))) if venue_cancels else 0
    n_amend = sum(1 for ln in win if AMEND_RE.search(ln) and not AMEND_FAIL_RE.search(ln))
    n_amend_fail = sum(1 for ln in win if AMEND_FAIL_RE.search(ln))
    cap = next((m.group(1) for ln in win if (m := CAP_RE.search(ln))), None)
    n_ioc = sum(1 for ln in win if IOC_RE.search(ln))
    qty = sum(abs(float(f["qty"])) for f in ep)
    vwap = sum(abs(float(f["qty"])) * float(f["price"]) for f in ep) / qty
    side = 1 if kind == "close_panic_long" else -1  # + = a favore
    slip = side * (vwap - first_p) / first_p * 100 + 0.0  # niente -0.000
    if abs(slip) < 0.0005:
        slip = 0.0
    # le fee si confrontano gia' arrotondate: 0.0150% e 0.0149% erano "0.015%, 0.015%" (04/12 09:25)
    fees = sorted({round(abs(float(f.get("fee_ratio") or 0)), 6) for f in ep})
    maker = all(fr <= maker_fee * 1.05 for fr in fees)
    key = f"{kind}|{ep[-1]['datetime'][:19]}"
    text = (
        f"{KINDS[kind]} {rome(end, '%d/%m')} | segnale {rome(signal, '%H:%M')}"
        f" → 1° ordine +{dur(first_t - signal)}"
        # l'uscita parte quando il bid supera pprice*(1+exit_min_gain): con il
        # segnale gia' valido puo' essere minuti dopo la candela (03/12 04:47)
        f"{f' (uscita avviata alle {rome(first_t)}: parte quando il bid supera la soglia)' if kind == 'close_panic_long' and first_t - signal > timedelta(seconds=60) else ''}"
        f" → fill +{dur(end - signal)}"
        f" ({len(ep)} fill) | {len(chain)} ordini, {n_amend} amend"
        f"{f' ({n_amend_fail} falliti)' if n_amend_fail else ''}, {n_rej + n_venue} rifiuti post-only"
        f"{f' ({n_venue} annullati dall’exchange)' if n_venue else ''}"
        f"{f', tetto taker ({cap}, {n_ioc} IOC)' if cap else ''}"
        f" | 1° prezzo {first_p:g}"
        f"{f' (strategia {lowered[first_t]:g}, abbassato su book)' if first_t in lowered else ''}"
        f" → fill {vwap:.5g} ({slip:+.3f}% a favore)"
        f" | fee {', '.join(dict.fromkeys(f'{x*100:.3f}%' for x in fees))} {'maker' if maker else 'NON maker'}"
    )
    return key, text


def main():
    inst = sys.argv[1]
    mode = sys.argv[2] if len(sys.argv) > 2 else "all"
    days = int(sys.argv[3]) if len(sys.argv) > 3 else 3
    log_glob, fdir, maker_fee = PROFILES[inst]
    fills = load_fills(fdir, days)
    eps = sorted(episodes(fills), key=lambda ep: ep[-1]["datetime"])
    if mode == "last":
        eps = eps[-1:]
    elif mode == "recent":  # tutti gli episodi dei giorni chiesti, con chiave
        eps = eps[-20:]
    if not eps:
        return
    since = utc(eps[0][0]["datetime"]) - timedelta(hours=1)
    lines = load_log(log_glob, since)
    for ep in eps:
        # solo Bybit rifiuta annullando dopo l'invio; su HL l'annullamento
        # segnalato e' quello del modify rifiutato, gia' contato dal ripiazzamento
        res = analyse(ep, lines, maker_fee, venue_cancels=inst == "bybit")
        if res is None:
            continue
        key, text = res
        print(f"{key}|{text}" if mode in ("last", "recent") else text)


if __name__ == "__main__":
    main()
