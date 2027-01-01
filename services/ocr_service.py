# ocr_service.py
import os
from threading import Lock

from PIL import Image

from services.tiny_ppocr import TinyPPOCR, group_rows


class OCRService:
    """
    PP-OCRv6 small 精簡版：只需要 onnxruntime、numpy、pillow。
    模型放在 models_OCR_onnx/，不會連網下載。
    """
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    DET_MODEL = os.path.join(BASE_DIR, 'models_OCR_onnx', 'PP-OCRv6_det_small.onnx')
    REC_MODEL = os.path.join(BASE_DIR, 'models_OCR_onnx', 'PP-OCRv6_rec_small.onnx')

    # 平均信心低於這個值，就把照片上下顛倒再讀一次
    DOUBTFUL_SCORE = 0.9

    # 記憶體小的主機用環境變數調低：OCR_MAX_SIDE 是偵測時照片的長邊，OCR_THREADS 是運算執行緒數
    MAX_SIDE = int(os.environ.get("OCR_MAX_SIDE", "2000"))
    THREADS = int(os.environ.get("OCR_THREADS", "4"))

    _engine = None
    _lock = Lock()

    @classmethod
    def get_engine(cls):
        """ 模型只載入一次 """
        with cls._lock:
            if cls._engine is None:
                cls._engine = TinyPPOCR(cls.DET_MODEL, cls.REC_MODEL, threads=cls.THREADS, max_side=cls.MAX_SIDE)
        return cls._engine

    @classmethod
    def ocr_process(cls, image):
        """
        辨識 Pillow 圖片，收據上的一列是一行，同列的欄位以 tab 分隔。
        沒有讀到文字時回傳 None
        """
        engine = cls.get_engine()
        lines = engine(image)
        if lines and cls._confidence(lines) < cls.DOUBTFUL_SCORE:
            turned = engine(image.transpose(Image.ROTATE_180))
            if turned and cls._confidence(turned) > cls._confidence(lines):
                lines = turned
        text = "\n".join("\t".join(line.text for line in row) for row in group_rows(lines))
        return text or None

    @staticmethod
    def _confidence(lines):
        """ 每個字的平均信心 """
        return sum(line.score * len(line.text) for line in lines) / sum(len(line.text) for line in lines)
