import os

from PIL import Image, ImageOps

# Pillow 超過這個值的兩倍才拒絕；放寬到能收 2 億畫素的手機照片
Image.MAX_IMAGE_PIXELS = 110_000_000


class UnreadableImage(ValueError):
    """這個檔案打不開；訊息是給使用者看的"""


class ImageService:
    FORMATS = ("JPEG", "PNG", "WEBP", "BMP", "TIFF", "GIF")
    # 記憶體小的主機（例如 Render 免費方案）用環境變數 IMAGE_MAX_SIDE 限制照片長邊，沒設定就不縮
    MAX_SIDE = int(os.environ.get("IMAGE_MAX_SIDE", "0") or 0)

    @staticmethod
    def preprocess_image(image_file):
        """ 打開照片，依手機記錄的方向轉正，回傳 RGB 的 Pillow 圖片 """
        try:
            with Image.open(image_file, formats=ImageService.FORMATS) as image:
                if ImageService.MAX_SIDE and max(image.size) > ImageService.MAX_SIDE:
                    # JPEG 可以直接用較小的尺寸（1/2、1/4…）解碼，不必先把整張大照片放進記憶體
                    scale = ImageService.MAX_SIDE / max(image.size)
                    image.draft("RGB", (round(image.width * scale), round(image.height * scale)))
                if image.mode.startswith("I;16"):     # 掃描器的 16 位元灰階，直接轉換會整張變白
                    image = image.point(lambda value: value / 257).convert("L")
                image = ImageOps.exif_transpose(image).convert("RGB")
                if ImageService.MAX_SIDE:
                    image.thumbnail((ImageService.MAX_SIDE, ImageService.MAX_SIDE), Image.LANCZOS)
                return image
        except Image.DecompressionBombError as error:
            raise UnreadableImage("這張照片的尺寸太大，請縮小後再試") from error
        except (OSError, SyntaxError, ValueError) as error:
            raise UnreadableImage("無法讀取這張圖片，請改用 JPG、PNG 或 WEBP") from error
