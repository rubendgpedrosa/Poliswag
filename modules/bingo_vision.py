"""Vision API screenshot reader for Community Day Bingo (Mistral / Vibe compatible).

Supports Pokémon GO screenshots in Portuguese, English or any other game language.
The vision model only extracts observed facts as JSON; deterministic Python in
`modules/bingo_judge.py` decides verification conservatively.
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import json
import logging
import re
from dataclasses import dataclass

import aiohttp
from PIL import Image

from modules.bingo_models import (
    FEMALE_SYMBOL,
    MALE_SYMBOL,
    Appraisal,
    CpReading,
    GroupCell,
    GroupScreen,
    normalise_key,
)

LOGGER = logging.getLogger(__name__)

MAX_VISION_DIM = 1600
VISION_TIMEOUT_S = 45

_DATE_NUM = re.compile(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})")
_DATE_ISO = re.compile(r"(\d{4})[/.\-](\d{1,2})[/.\-](\d{1,2})")
_VALID_TAGS = frozenset({"XXL", "XXS", "XL", "XS"})

SYSTEM_PROMPT = (
    "És um extrator rigoroso de dados de capturas de ecrã do Pokémon GO "
    "(em português, inglês ou qualquer outro idioma). "
    "Responde APENAS com um objeto JSON válido, sem texto fora do JSON. "
    "Nunca inventes valores: se algo não estiver legível ou estiver tapado, usa null ou false."
)

USER_PROMPT = """Analisa esta captura de ecrã do Pokémon GO e devolve JSON com esta estrutura exata:

1. Se for a página individual de um Pokémon (com ou sem avaliação/Appraise aberta):
{
  "screen_type": "pokemon",
  "cp": 1234,
  "cp_confident": true,
  "cp_candidates": [1234],
  "species_candy": "PAWNIARD",
  "species_caught_line": "PAWNIARD",
  "species_visual": "PAWNIARD",
  "species_name": "Pawniard",
  "caught_date_raw": "13/12/2026",
  "size_tag": "XXL",
  "size_tag_checked": true,
  "size_tag_record": false,
  "gender": "male"
}
Regras para "pokemon":
- "cp": o número grande de CP/PC no topo (inteiro) ou null se ilegível.
- "cp_confident": true apenas se todos os dígitos forem claros; caso contrário false e inclui leituras alternativas em "cp_candidates".
- "species_candy": nome da espécie na linha de doces (ex.: "DOCE DE VULPIX" ou "VULPIX CANDY" -> "VULPIX"). Usa o nome oficial em inglês da espécie (ex.: "ALOLAN VULPIX" se for forma regional).
- "species_caught_line": espécie na frase de captura da avaliação ("Este X foi apanhado..." / "This X was caught..."), ou null se não visível.
- "species_visual": espécie (e forma regional, ex.: "ALOLAN VULPIX", "GALARIAN SLOWPOKE") visível na arte do Pokémon.
- "species_name": texto do nome/alcunha mostrado por baixo do Pokémon.
- "caught_date_raw": data exata de captura escrita na avaliação (ex.: "13/12/2026" ou "2026-12-13"), ou null se a avaliação não estiver aberta / data ilegível.
- "size_tag": apenas "XXL", "XXS", "XL" ou "XS" se existir o selo/etiqueta azul-esverdeado ou dourado junto à altura/peso; null se não houver selo. Nunca confundas XL com XXL nem XS com XXS; se o selo estiver parcialmente tapado, põe size_tag=null e size_tag_checked=false.
- "size_tag_checked": true se a zona de altura/peso estiver visível de forma clara (mesmo que não exista selo); false se estiver tapada ou cortada.
- "size_tag_record": true se o selo for dourado (recorde pessoal).
- "gender": "male" (símbolo ♂ azul), "female" (símbolo ♀ rosa/vermelho), "none" (zona visível sem ícone, ex. Pokémon sem género) ou "unknown" (tapado/incerto).

2. Se for a grelha/lista de Pokémon (vários Pokémon em 3 colunas com CP/PC por cima):
{
  "screen_type": "group",
  "cells": [
    {
      "row": 0,
      "col": 0,
      "cp": 412,
      "cp_confident": true,
      "glow": true,
      "shiny": false,
      "name": "Pawniard"
    }
  ]
}
Regras para "group":
- Lista cada célula visível com CP/PC legível (row 0..N, col 0..2).
- "glow": true APENAS se existir o halo azul claro circular atrás do Pokémon (capturado nas últimas 24h). Não confundas um Pokémon shiny azulado nem os brilhos de shiny com o halo.
- "shiny": true se aparecer o ícone de estrelas brilhantes junto ao CP/PC.
- "name": texto por baixo do sprite (ou null se cortado).

3. Se não for nenhuma das duas capturas:
{"screen_type": "unknown"}"""


class VisionError(Exception):
    """Raised when the Vision API call fails or returns invalid data."""


@dataclass
class ParsedScreenshot:
    kind: str  # "pokemon" | "group" | "unknown"
    appraisal: Appraisal | None = None
    group: GroupScreen | None = None


def parse_caught_dates(
    raw: str | None,
) -> tuple[list[dt.date], str | None]:
    """Parse a raw catch date string into candidate date(s) and inferred dmy/mdy order."""
    if not raw or not isinstance(raw, str):
        return [], None
    text = raw.strip()
    iso = _DATE_ISO.search(text)
    if iso:
        y, m, d = int(iso.group(1)), int(iso.group(2)), int(iso.group(3))
        try:
            return [dt.date(y, m, d)], None
        except ValueError:
            return [], None

    match = _DATE_NUM.search(text)
    if not match:
        return [], None
    a, b, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if year < 100:
        year += 2000
    date_order: str | None = None
    if a > 12 and b <= 12:
        date_order = "dmy"
    elif b > 12 and a <= 12:
        date_order = "mdy"
    candidates: list[dt.date] = []
    for day, month in ((a, b), (b, a)):
        try:
            parsed = dt.date(year, month, day)
        except ValueError:
            continue
        if parsed not in candidates:
            candidates.append(parsed)
    return candidates, date_order


def _extract_json(content: str) -> dict:
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise VisionError("A resposta da análise de imagem não veio em JSON válido.")
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise VisionError(
            "Não consegui interpretar o JSON da análise de imagem."
        ) from exc
    if not isinstance(data, dict):
        raise VisionError("Resposta inesperada da análise de imagem.")
    return data


def _to_int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        val = int(str(value).strip())
        return val if 10 <= val <= 9999 else None
    except ValueError:
        return None


def parse_vision_payload(payload: dict) -> ParsedScreenshot:
    """Convert raw JSON from the vision model into Appraisal or GroupScreen."""
    screen_type = str(payload.get("screen_type", "unknown")).strip().lower()
    if screen_type == "pokemon":
        cp_best = _to_int(payload.get("cp"))
        raw_cands = payload.get("cp_candidates") or []
        cands: list[int] = []
        if cp_best is not None:
            cands.append(cp_best)
        if isinstance(raw_cands, list):
            for item in raw_cands:
                val = _to_int(item)
                if val is not None and val not in cands:
                    cands.append(val)
        cp_conf = bool(payload.get("cp_confident")) and cp_best is not None

        hints: dict[str, str] = {}
        for field_name, hint_key in (
            ("species_caught_line", "caught_line"),
            ("species_candy", "candy"),
            ("species_visual", "visual"),
            ("species_name", "name"),
        ):
            raw_val = payload.get(field_name)
            if isinstance(raw_val, str) and raw_val.strip():
                norm = normalise_key(raw_val)
                if norm:
                    hints[hint_key] = norm

        caught_raw = payload.get("caught_date_raw")
        caught_raw_str = str(caught_raw).strip() if caught_raw else None
        caught_on, date_order = parse_caught_dates(caught_raw_str)

        raw_tag = payload.get("size_tag")
        tag = (
            str(raw_tag).strip().upper()
            if isinstance(raw_tag, str) and str(raw_tag).strip().upper() in _VALID_TAGS
            else None
        )
        tag_checked = bool(payload.get("size_tag_checked")) or (tag is not None)
        tag_record = bool(payload.get("size_tag_record")) and (tag is not None)

        raw_gender = str(payload.get("gender") or "").strip().lower()
        gender: str | None = None
        if raw_gender in ("male", "m", "♂"):
            gender = MALE_SYMBOL
        elif raw_gender in ("female", "f", "♀"):
            gender = FEMALE_SYMBOL

        return ParsedScreenshot(
            kind="pokemon",
            appraisal=Appraisal(
                cp=CpReading(candidates=cands, confident=cp_conf),
                species_hints=hints,
                caught_on=caught_on,
                caught_raw=caught_raw_str,
                date_order=date_order,
                tag=tag,
                tag_checked=tag_checked,
                tag_record=tag_record,
                gender=gender,
            ),
        )

    if screen_type == "group":
        cells: list[GroupCell] = []
        for idx, item in enumerate(payload.get("cells") or []):
            if not isinstance(item, dict):
                continue
            cp = _to_int(item.get("cp"))
            if cp is None:
                continue
            row = int(item.get("row", idx // 3))
            col = int(item.get("col", idx % 3))
            shiny = bool(item.get("shiny"))
            glow = bool(item.get("glow")) and not shiny
            name = item.get("name")
            name_str = (
                str(name).strip() if isinstance(name, str) and name.strip() else None
            )
            cells.append(
                GroupCell(
                    row=row,
                    col=col,
                    cp=cp,
                    cp_confident=bool(item.get("cp_confident", True)),
                    glow=glow,
                    shiny=shiny,
                    name=name_str,
                )
            )
        return ParsedScreenshot(kind="group", group=GroupScreen(cells=cells))

    return ParsedScreenshot(kind="unknown")


def encode_image_for_vision(image: Image.Image) -> tuple[str, str]:
    """Resize if oversized and encode as base64 PNG/JPEG entirely in memory."""
    rgb = image.convert("RGB")
    if max(rgb.size) > MAX_VISION_DIM:
        rgb.thumbnail((MAX_VISION_DIM, MAX_VISION_DIM), Image.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=88, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"


class BingoVisionClient:
    """Async OpenAI-compatible Vision API client (Mistral / Vibe API)."""

    def __init__(
        self,
        api_url: str,
        api_key: str,
        model: str,
        *,
        timeout_s: int = VISION_TIMEOUT_S,
    ) -> None:
        self.api_url = (api_url or "").strip()
        self.api_key = (api_key or "").strip()
        self.model = (model or "mistral-5-0-flash").strip()
        self.timeout_s = timeout_s

    @property
    def available(self) -> bool:
        return bool(self.api_url and self.api_key)

    async def analyze(self, image: Image.Image) -> ParsedScreenshot:
        if not self.available:
            raise VisionError(
                "A verificação automática de capturas ainda não está configurada "
                "(falta `BINGO_VISION_API_KEY` ou `MISTRAL_API_KEY`). "
                "Pede à moderação para ativar ou rever a captura."
            )
        b64, media_type = encode_image_for_vision(image)
        body = {
            "model": self.model,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": USER_PROMPT},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{media_type};base64,{b64}"},
                        },
                    ],
                },
            ],
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=self.timeout_s)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    self.api_url, headers=headers, json=body
                ) as resp:
                    if resp.status in (401, 403):
                        LOGGER.error(
                            "Bingo Vision API auth failed: HTTP %s", resp.status
                        )
                        raise VisionError(
                            "A chave da API de visão foi recusada. Avisa a moderação."
                        )
                    if resp.status == 429:
                        raise VisionError(
                            "O serviço de leitura de capturas está temporariamente ocupado. "
                            "Tenta de novo dentro de alguns segundos."
                        )
                    if resp.status >= 400:
                        text = await resp.text()
                        LOGGER.warning(
                            "Bingo Vision API HTTP %s: %s", resp.status, text[:200]
                        )
                        raise VisionError(
                            "Não consegui analisar a captura agora. Tenta novamente ou pede revisão à moderação."
                        )
                    data = await resp.json()
        except aiohttp.ClientError as exc:
            LOGGER.warning("Bingo Vision API transport error: %s", exc)
            raise VisionError(
                "Erro de ligação ao serviço de análise de capturas. Tenta novamente."
            ) from exc

        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise VisionError("Resposta vazia da análise de imagem.") from exc
        if isinstance(content, list):
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        parsed = _extract_json(str(content))
        return parse_vision_payload(parsed)
