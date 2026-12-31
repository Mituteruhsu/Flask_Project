import cv2
import numpy as np


class UnreadableImage(ValueError):
    """這個檔案打不開；訊息是給使用者看的"""


class ImageService:
# =======================================
#       Image 預處理與辨識演算法
# =======================================
    @staticmethod
    def preprocess_image(image_file):
        data = np.fromfile(image_file, dtype=np.uint8)
        img = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
        if img is None:
            raise UnreadableImage("無法讀取這張圖片，請改用 JPG、PNG 或 WEBP")
        print(f"✅ 圖片讀取成功！尺寸為: {img.shape[1]}x{img.shape[0]}\n格式: {type(img)}")
        return img
