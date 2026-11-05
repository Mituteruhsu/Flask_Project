# models/data_models/ocr_model.py

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class OCRTextBlock:
    """單一文字辨識區塊"""
    text: str
    bbox: tuple
    confidence: float


@dataclass
class OCRResult:
    """OCR 引擎完整辨識結果"""
    blocks: list[OCRTextBlock]
    engine: str = "RapidOCR"
    elapsed: float = 0.0
    elapsed_list: list = field(default_factory=list)
    raw_result: Optional[Any] = field(
        default=None,
        repr=False,
        compare=False
    )