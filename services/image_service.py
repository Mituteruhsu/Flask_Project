import os

from PIL import Image, ImageOps

# Pillow 超過這個值的兩倍才拒絕；放寬到能收 2 億畫素的手機照片
Image.MAX_IMAGE_PIXELS = 110_000_000


class UnreadableImage(ValueError):
    """這個檔案打不開；訊息是給使用者看的"""


class ImageService:
    FORMATS = ("JPEG", "PNG", "WEBP", "BMP", "TIFF", "GIF")
    # 記憶體小的主機（例如 Render 免費方案）用環境變數限制照片長邊，沒設定就不縮：
    # IMAGE_MAX_SIDE 給文字辨識用；QR_MAX_SIDE 給 QR Code 用，要留高一點，收據上的 QR Code 很小
    MAX_SIDE = int(os.environ.get("IMAGE_MAX_SIDE", "0") or 0)
    QR_MAX_SIDE = int(os.environ.get("QR_MAX_SIDE", "0") or 0)

    @staticmethod
    def preprocess_image(image_file, max_side=None):
        """ 打開照片，依手機記錄的方向轉正，回傳 RGB 的 Pillow 圖片；max_side 沒給時用 MAX_SIDE """
        max_side = ImageService.MAX_SIDE if max_side is None else max_side
        try:
            with Image.open(image_file, formats=ImageService.FORMATS) as image:
                if max_side and max(image.size) > max_side:
                    # JPEG 可以直接用較小的尺寸（1/2、1/4…）解碼，不必先把整張大照片放進記憶體
                    scale = max_side / max(image.size)
                    image.draft("RGB", (round(image.width * scale), round(image.height * scale)))
                if image.mode.startswith("I;16"):     # 掃描器的 16 位元灰階，直接轉換會整張變白
                    image = image.point(lambda value: value / 257).convert("L")
                image = ImageOps.exif_transpose(image).convert("RGB")
                return ImageService.shrink(image, max_side)
        except Image.DecompressionBombError as error:
            raise UnreadableImage("這張照片的尺寸太大，請縮小後再試") from error
        except (OSError, SyntaxError, ValueError) as error:
            raise UnreadableImage("無法讀取這張圖片，請改用 JPG、PNG 或 WEBP") from error

    @staticmethod
    def shrink(image, max_side):
        """ 長邊超過 max_side 時縮小（回傳新的圖片）；max_side 為 0 或照片夠小時原樣回傳 """
        if not max_side or max(image.size) <= max_side:
            return image
        smaller = image.copy()
        smaller.thumbnail((max_side, max_side), Image.LANCZOS)
        return smaller
