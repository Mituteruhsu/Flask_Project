# services/image_service.py
from PIL import Image, ImageOps, UnidentifiedImageError


class ImageService:
    @staticmethod
    def preprocess_image(image_file):
        """ 讀取圖片（路徑或檔案物件），依 EXIF 轉正後回傳 RGB 的 PIL Image """
        try:
            return ImageOps.exif_transpose(Image.open(image_file)).convert("RGB")
        except (UnidentifiedImageError, OSError) as e:
            raise ValueError("圖片無法讀取，請確認檔案格式") from e
