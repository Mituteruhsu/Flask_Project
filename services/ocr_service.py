# services/ocr_service.py
import os
from threading import Lock

from services.tiny_ppocr import TinyPPOCR, group_rows


class OCRService:
    """
    PP-OCRv6 small（繁中 / 簡中 / 英文 / 數字）。
    只需要 onnxruntime + numpy + pillow，模型放在 models_OCR_onnx/，不會連網下載。
    """
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    DET_MODEL = os.path.join(BASE_DIR, 'models_OCR_onnx', 'PP-OCRv6_det_small.onnx')
    REC_MODEL = os.path.join(BASE_DIR, 'models_OCR_onnx', 'PP-OCRv6_rec_small.onnx')

    _engine = None
    _lock = Lock()

    @classmethod
    def get_engine(cls):
        """ 單例：模型只載入一次 """
        with cls._lock:
            if cls._engine is None:
                cls._engine = TinyPPOCR(cls.DET_MODEL, cls.REC_MODEL)
        return cls._engine

    @classmethod
    def ocr_process(cls, image):
        """ 回傳純文字：收據上的一列 = 一行，同列的欄位以 tab 分隔；沒有文字時回傳空字串 """
        rows = group_rows(cls.get_engine()(image))
        return "\n".join("\t".join(line.text for line in row) for row in rows)
