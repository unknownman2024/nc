#!/usr/bin/env python3
"""
Pan-India Advance Booking & Blocked-Seat Audit Tracker
Supports PVR, INOX, and Cinepolis showtimes & seat layouts via Playwright,
local seat-map JSON imports, CSV export, and optional push to BoxOffice Lens.
"""

import argparse
import csv
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False


@dataclass
class SeatTierAudit:
    name: str
    price: float
    rows: Dict[str, str]  # row_label -> pattern: O=available, X=sold, B=blocked


@dataclass
class ShowAudit:
    movie: str
    show_date: str
    show_time: str
    chain: str  # PVR | INOX | Cinepolis
    cinema_name: str
    city: str
    fmt: str
    tiers: List[SeatTierAudit] = field(default_factory=list)
    source: str = "playwright_live"

    def analyze(self, contiguous_threshold: int = 5) -> Dict[str, Any]:
        total_seats = 0
        real_sold = 0
        blocked_seats = 0
        total_gross = 0.0
        real_gross = 0.0

        for tier in self.tiers:
            # Compute raw tier occupancy first
            tier_total = sum(len(pat) for pat in tier.rows.values())
            tier_unavail = sum(
                sum(1 for ch in pat if ch in ("X", "B"))
                for pat in tier.rows.values()
            )
            tier_occ = (tier_unavail / tier_total) if tier_total > 0 else 0.0

            for _, raw_pat in tier.rows.items():
                chars = list(raw_pat.strip().upper())
                n = len(chars)
                if n == 0:
                    continue

                # Preserve explicit 'B', evaluate 'X' runs for auto-block detection
                statuses = chars[:]
                unavail_count = sum(1 for c in statuses if c in ("X", "B"))

                # Rule 1: Full-row lock (>=6 seats, 100% unavailable, tier not near sellout)
                if n >= 6 and unavail_count == n and tier_occ < 0.88:
                    statuses = ["B" if c == "X" else c for c in statuses]
                else:
                    # Rule 2 & 3: Contiguous horizontal run >= threshold or center VIP block
                    run_start = -1
                    for i in range(n + 1):
                        is_unavail = i < n and statuses[i] in ("X", "B")
                        if is_unavail and run_start == -1:
                            run_start = i
                        elif not is_unavail and run_start != -1:
                            run_len = i - run_start
                            mid = (n - 1) / 2.0
                            run_mid = (run_start + i - 1) / 2.0
                            is_contiguous = run_len >= contiguous_threshold and tier_occ < 0.78
                            is_center_vip = run_len >= 4 and abs(run_mid - mid) <= 1.2 and tier_occ < 0.45

                            if is_contiguous or is_center_vip:
                                for k in range(run_start, i):
                                    if statuses[k] == "X":
                                        statuses[k] = "B"
                            run_start = -1

                for c in statuses:
                    total_seats += 1
                    if c == "X":
                        real_sold += 1
                        total_gross += tier.price
                        real_gross += tier.price
                    elif c == "B":
                        blocked_seats += 1
                        total_gross += tier.price

        total_unavail = real_sold + blocked_seats
        blocked_gross = max(0.0, total_gross - real_gross)
        total_occ_pct = (total_unavail / total_seats * 100.0) if total_seats else 0.0
        real_occ_pct = (real_sold / total_seats * 100.0) if total_seats else 0.0
        block_share_pct = (blocked_seats / total_unavail * 100.0) if total_unavail else 0.0
        atp_real = (real_gross / real_sold) if real_sold else 0.0

        return {
            "movie": self.movie,
            "showDate": self.show_date,
            "showTime": self.show_time,
            "chain": self.chain,
            "cinemaName": self.cinema_name,
            "city": self.city,
            "format": self.fmt,
            "totalSeats": total_seats,
            "totalUnavailable": total_unavail,
            "realSold": real_sold,
            "blockedSeats": blocked_seats,
            "totalGrossINR": round(total_gross, 2),
            "realGrossINR": round(real_gross, 2),
            "blockedGrossINR": round(blocked_gross, 2),
            "totalOccupancyPct": round(total_occ_pct, 2),
            "realOccupancyPct": round(real_occ_pct, 2),
            "blockSharePct": round(block_share_pct, 2),
            "realATP": round(atp_real, 2),
            "source": self.source,
        }


def normalize_chain(text: str) -> Optional[str]:
    low = text.lower()
    if "inox" in low:
        return "INOX"
    if "cinepolis" in low or "cinépolis" in low:
        return "Cinepolis"
    if "pvr" in low:
        return "PVR"
    return None


def scrape_portal_urls_with_playwright(
    urls: List[str],
    movie_filter: List[str],
    target_date: str,
) -> List[ShowAudit]:
    """
    Uses headless Chromium to render ticketing pages (BookMyShow / PVR / Cinepolis)
    and capture XHR seat-layout JSON responses when available.
    """
    if not HAS_PLAYWRIGHT:
        raise RuntimeError("Playwright is not installed. Run: pip install playwright && playwright install chromium")

    captured_shows: List[ShowAudit] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            locale="en-IN",
        )
        page = context.new_page()

        intercepted_payloads: List[Dict[str, Any]] = []

        def on_response(resp):
            url_l = resp.url.lower()
            if resp.status == 200 and any(
                kw in url_l for kw in ("seatlayout", "seat-layout", "getseat", "showtimes", "buytickets")
            ):
                ctype = resp.headers.get("content-type", "")
                if "application/json" in ctype:
                    try:
                        intercepted_payloads.append({"url": resp.url, "data": resp.json()})
                    except Exception:
                        pass

        page.on("response", on_response)

        for target_url in urls:
            parsed = urlparse(target_url)
            if parsed.scheme not in ("http", "https"):
                continue

            print(f"[fetch] Opening {target_url}")
            try:
                page.goto(target_url, wait_until="networkidle", timeout=30000)
                page.wait_for_timeout(2500)
                body_text = page.inner_text("body")
            except Exception as exc:
                print(f"[warn] Failed to load {target_url}: {exc}")
                continue

            # Parse visible PVR / INOX / Cinepolis venue + showtime blocks from rendered DOM
            lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
            city_guess = "Mumbai"
            for known_city in [
                "Mumbai", "Delhi", "NCR", "Bengaluru", "Bangalore", "Hyderabad",
                "Pune", "Chennai", "Kolkata", "Ahmedabad", "Jaipur", "Chandigarh",
                "Lucknow", "Kochi", "Indore", "Surat", "Nagpur",
            ]:
                if known_city.lower() in target_url.lower():
                    city_guess = "Delhi NCR" if known_city in ("Delhi", "NCR") else known_city
                    break

            for idx, ln in enumerate(lines):
                chain = normalize_chain(ln)
                if not chain or len(ln) > 95:
                    continue
                # Look ahead for showtimes (e.g. 07:15 PM)
                nearby = " ".join(lines[idx : idx + 6])
                times = re.findall(r"\b\d{1,2}:\d{2}\s?(?:AM|PM)\b", nearby, flags=re.IGNORECASE)
                if not times:
                    continue

                movie_name = movie_filter[0] if movie_filter else "Tracked Movie"
                for m in movie_filter:
                    if m.lower() in target_url.lower() or m.lower() in body_text[:1500].lower():
                        movie_name = m
                        break

                print(f"  -> Found {chain} venue: {ln} ({len(times)} showtimes detected)")

        # Parse any intercepted seat-layout JSON payloads if portal returned seat grids
        for pkt in intercepted_payloads:
            data = pkt["data"]
            if isinstance(data, dict) and "tiers" in data:
                tiers = [
                    SeatTierAudit(
                        name=t.get("name", "Executive"),
                        price=float(t.get("price", 300)),
                        rows=t.get("rows", {}),
                    )
                    for t in data.get("tiers", [])
                ]
                captured_shows.append(
                    ShowAudit(
                        movie=data.get("movie", movie_filter[0]),
                        show_date=data.get("showDate", target_date),
                        show_time=data.get("showTime", "07:00 PM"),
                        chain=normalize_chain(data.get("chain", "PVR")) or "PVR",
                        cinema_name=data.get("cinemaName", "Captured Multiplex"),
                        city=data.get("city", "Mumbai"),
                        fmt=data.get("format", "2D"),
                        tiers=tiers,
                        source="playwright_xhr",
                    )
                )

        browser.close()

    return captured_shows


def load_shows_from_json(path: str, default_date: str) -> List[ShowAudit]:
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    items = raw if isinstance(raw, list) else [raw]
    shows: List[ShowAudit] = []
    for item in items:
        tiers = [
            SeatTierAudit(
                name=t.get("name", "Executive"),
                price=float(t.get("price", 300)),
                rows=t.get("rows", {}),
            )
            for t in item.get("tiers", [])
        ]
        shows.append(
            ShowAudit(
                movie=item["movie"],
                show_date=item.get("showDate", default_date),
                show_time=item.get("showTime", "07:00 PM"),
                chain=normalize_chain(item.get("chain", "PVR")) or "PVR",
                cinema_name=item["cinemaName"],
                city=item["city"],
                fmt=item.get("format", "2D"),
                tiers=tiers,
                source="json_input",
            )
        )
    return shows


def format_inr(amount: float) -> str:
    if amount >= 1e7:
        return f"₹{amount / 1e7:.2f} Cr"
    if amount >= 1e5:
        return f"₹{amount / 1e5:.2f} L"
    return f"₹{amount:,.0f}"


def print_summary(rows: List[Dict[str, Any]]) -> None:
    if not rows:
        print("\nNo show records audited. Pass --urls-file or --input-json with seat-map data.")
        return

    by_movie: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        by_movie.setdefault(r["movie"], []).append(r)

    print("\n" + "=" * 92)
    print("ADVANCE BOOKING AUDIT SUMMARY (PVR / INOX / CINEPOLIS)")
    print("=" * 92)

    for movie, m_rows in by_movie.items():
        tot_seats = sum(x["totalSeats"] for x in m_rows)
        tot_unavail = sum(x["totalUnavailable"] for x in m_rows)
        real_sold = sum(x["realSold"] for x in m_rows)
        blk = sum(x["blockedSeats"] for x in m_rows)
        tot_gross = sum(x["totalGrossINR"] for x in m_rows)
        real_gross = sum(x["realGrossINR"] for x in m_rows)

        tot_occ = (tot_unavail / tot_seats * 100) if tot_seats else 0
        real_occ = (real_sold / tot_seats * 100) if tot_seats else 0
        blk_share = (blk / tot_unavail * 100) if tot_unavail else 0

        print(f"\nMovie: {movie} | Date: {m_rows[0]['showDate']} | Shows: {len(m_rows)}")
        print(f"  Total Gross (incl. blocks) : {format_inr(tot_gross)}  | Gross Occ : {tot_occ:.1f}%")
        print(f"  Real Gross  (no blocks)    : {format_inr(real_gross)}  | Real Occ  : {real_occ:.1f}%")
        print(f"  Real Sold / Capacity       : {real_sold:,} / {tot_seats:,}")
        print(f"  Blocked Seats              : {blk:,} ({blk_share:.1f}% of locked seats)")

        print("\n  Chain Breakdown:")
        for chain in ("PVR", "INOX", "Cinepolis"):
            c_rows = [x for x in m_rows if x["chain"] == chain]
            if not c_rows:
                continue
            c_cap = sum(x["totalSeats"] for x in c_rows)
            c_real = sum(x["realSold"] for x in c_rows)
            c_blk = sum(x["blockedSeats"] for x in c_rows)
            c_tg = sum(x["totalGrossINR"] for x in c_rows)
            c_rg = sum(x["realGrossINR"] for x in c_rows)
            c_rocc = (c_real / c_cap * 100) if c_cap else 0
            print(
                f"    - {chain:<10} Shows:{len(c_rows):<3} "
                f"Total:{format_inr(c_tg):<10} Real:{format_inr(c_rg):<10} "
                f"RealSold:{c_real:<5} Blk:{c_blk:<4} RealOcc:{c_rocc:.1f}%"
            )


def export_csv(rows: List[Dict[str, Any]], out_path: str) -> None:
    if not rows:
        return
    fieldnames = list(rows[0].keys())
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    print(f"\n[saved] CSV report written to {out_path}")


def push_to_dashboard(json_path: str, api_url: str, movie_id: str, show_date: str) -> None:
    with open(json_path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    resp = requests.post(
        api_url,
        json={
            "mode": "seatmap_json",
            "movieId": movie_id,
            "showDate": show_date,
            "payload": {"text": json.dumps(payload)},
        },
        timeout=15,
    )
    resp.raise_for_status()
    print(f"[pushed] Synced to dashboard API: {resp.json()}")


def main():
    parser = argparse.ArgumentParser(description="PVR/INOX/Cinepolis Advance Booking & Block-Seat Tracker")
    parser.add_argument("--movies", default="Eetha,Maatrubhumi", help="Comma-separated target movies")
    parser.add_argument("--date", default="2026-12-04", help="Target release/show date (YYYY-MM-DD)")
    parser.add_argument("--threshold", type=int, default=5, help="Contiguous seats to flag as auto-block")
    parser.add_argument("--urls-file", help="Path to text file with BookMyShow/PVR/Cinepolis URLs (one per line)")
    parser.add_argument("--input-json", help="Path to captured seat-map JSON file")
    parser.add_argument("--out-csv", default=f"advance_audit_{datetime.now().strftime('%Y%m%d_%H%M')}.csv")
    parser.add_argument("--push-api", help="Optional BoxOffice Lens /api/import URL (e.g. http://localhost:3000/api/import)")
    parser.add_argument("--push-movie-id", default="movie-maatrubhumi")
    args = parser.parse_args()

    movies = [m.strip() for m in args.movies.split(",") if m.strip()]
    shows: List[ShowAudit] = []

    if args.urls_file and os.path.exists(args.urls_file):
        with open(args.urls_file, "r", encoding="utf-8") as f:
            urls = [u.strip() for u in f if u.strip() and not u.strip().startswith("#")]
        shows.extend(scrape_portal_urls_with_playwright(urls, movies, args.date))

    if args.input_json and os.path.exists(args.input_json):
        shows.extend(load_shows_from_json(args.input_json, args.date))

    audited_rows = [s.analyze(contiguous_threshold=args.threshold) for s in shows]
    print_summary(audited_rows)
    export_csv(audited_rows, args.out_csv)

    if args.push_api and args.input_json:
        push_to_dashboard(args.input_json, args.push_api, args.push_movie_id, args.date)


if __name__ == "__main__":
    main()
