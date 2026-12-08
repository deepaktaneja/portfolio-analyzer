"""Auto-refreshing AMFI Semi-Annual Market-Cap Classification Service."""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

AMFI_CAP_PAGE = "https://www.amfiindia.com/otherdata/categorisation-of-stocks"
DEFAULT_CAP_CSV = Path("data/mf/amfi_market_cap.csv")
DEFAULT_META_JSON = Path("data/mf/amfi_market_cap.meta.json")
MAX_AGE_DAYS = 180  # Semi-annual (January & July)


class AMFIMarketCapService:
    """Fetches and caches AMFI's semi-annual stock market-cap list (Rank 1-100 Large, 101-250 Mid, 251+ Small)."""

    def __init__(
        self,
        csv_path: str | Path = DEFAULT_CAP_CSV,
        meta_path: str | Path = DEFAULT_META_JSON,
        max_age_days: int = MAX_AGE_DAYS,
    ):
        self.csv_path = Path(csv_path)
        self.meta_path = Path(meta_path)
        self.max_age_days = max_age_days

    def is_stale(self) -> bool:
        if not self.csv_path.is_file() or self.csv_path.stat().st_size < 100:
            return True
        last_updated = self.last_updated_timestamp()
        if last_updated is None:
            return True
        age_days = (time.time() - last_updated) / 86400.0
        if age_days >= self.max_age_days:
            return True
        # Trigger refresh when crossing a new Jan/Jul AMFI semi-annual cycle
        now = datetime.now(timezone.utc)
        fetched = datetime.fromtimestamp(last_updated, tz=timezone.utc)
        current_half = (now.year, 1 if now.month <= 6 else 2)
        fetched_half = (fetched.year, 1 if fetched.month <= 6 else 2)
        return current_half > fetched_half and now.month in (1, 2, 7, 8)

    def last_updated_timestamp(self) -> float | None:
        if self.meta_path.is_file():
            try:
                data = json.loads(self.meta_path.read_text(encoding="utf-8"))
                if "updated_at" in data:
                    return float(data["updated_at"])
            except Exception:
                pass
        if self.csv_path.is_file():
            return self.csv_path.stat().st_mtime
        return None

    def ensure_fresh(self, force: bool = False) -> Path:
        """Return path to CSV, auto-downloading from AMFI if missing or > 6 months old."""
        if not force and not self.is_stale():
            return self.csv_path
        try:
            self.refresh()
        except Exception as exc:
            logger.warning("AMFI market-cap auto-refresh failed (using cached file): %s", exc)
        return self.csv_path

    def refresh(self) -> int:
        """Download latest AMFI Market-Cap Excel and save normalized CSV."""
        import httpx

        year = datetime.now().year
        candidate_urls = [
            f"https://portal.amfiindia.com/spages/AverageMarketCapitalization30Jun{year}.xlsx",
            f"https://portal.amfiindia.com/spages/AverageMarketCapitalization31Dec{year - 1}.xlsx",
        ]
        try:
            page = httpx.get(AMFI_CAP_PAGE, timeout=20, follow_redirects=True)
            if page.status_code == 200:
                links = re.findall(
                    r'href=["\']([^"\']+AverageMarketCapitalization[^"\']+\.xlsx?)["\']',
                    page.text,
                    re.I,
                )
                for link in links:
                    full_url = link if link.startswith("http") else f"https://www.amfiindia.com{link}"
                    if full_url not in candidate_urls:
                        candidate_urls.insert(0, full_url)
        except Exception as exc:
            logger.debug("AMFI index page lookup failed: %s", exc)

        excel_bytes = None
        used_url = None
        for url in candidate_urls:
            try:
                resp = httpx.get(url, timeout=30, follow_redirects=True)
                if resp.status_code == 200 and len(resp.content) > 10_000:
                    excel_bytes = resp.content
                    used_url = url
                    break
            except Exception:
                continue

        if not excel_bytes:
            raise RuntimeError("Could not download AMFI market-cap Excel from any candidate URL")

        rows_out = self._parse_excel(excel_bytes)
        if not rows_out:
            raise RuntimeError("Parsed 0 valid ISIN rows from AMFI Excel")

        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        with self.csv_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["ISIN", "Symbol", "Name", "Rank", "Category"])
            writer.writeheader()
            writer.writerows(rows_out)

        self.meta_path.write_text(
            json.dumps(
                {
                    "updated_at": time.time(),
                    "updated_iso": datetime.now(timezone.utc).isoformat(),
                    "source_url": used_url,
                    "row_count": len(rows_out),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        logger.info("Updated AMFI market-cap list (%d stocks) from %s", len(rows_out), used_url)
        return len(rows_out)

    @staticmethod
    def _parse_excel(excel_bytes: bytes) -> list[dict]:
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(excel_bytes), read_only=True, data_only=True)
            raw_rows = list(wb.active.iter_rows(values_only=True))
        except Exception:
            import pandas as pd
            raw_rows = pd.read_excel(io.BytesIO(excel_bytes), header=None).values.tolist()

        isin_re = re.compile(r"^IN[E0][A-Z0-9]{9}$")
        rows_out = []
        for r in raw_rows:
            cells = [str(c).strip() if c is not None else "" for c in r]
            isin = next((c for c in cells if isin_re.match(c)), "")
            if not isin:
                continue
            isin_idx = cells.index(isin)
            rank_val = next((int(c) for c in cells[:isin_idx] if c.isdigit()), None)
            name = cells[isin_idx - 1] if isin_idx >= 1 else ""
            symbol = cells[isin_idx + 1] if len(cells) > isin_idx + 1 else ""
            cat = next((c for c in cells if c.lower() in ("large cap", "mid cap", "small cap")), "")
            if not cat and rank_val is not None:
                cat = "Large Cap" if rank_val <= 100 else ("Mid Cap" if rank_val <= 250 else "Small Cap")
            rows_out.append({
                "ISIN": isin,
                "Symbol": symbol,
                "Name": name,
                "Rank": rank_val if rank_val is not None else "",
                "Category": cat,
            })
        return rows_out

    def load_lookup(self) -> dict[str, str]:
        """Ensure CSV is up-to-date (<= 6 months old) and return {ISIN: CapBucket}."""
        self.ensure_fresh()
        mapping: dict[str, str] = {}
        if not self.csv_path.is_file():
            return mapping
        with self.csv_path.open(newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                isin = (row.get("ISIN") or "").strip().upper()
                cat = (row.get("Category") or "").strip()
                if isin and cat:
                    mapping[isin] = cat
        return mapping
