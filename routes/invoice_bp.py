# routes/invoice_bp.py
import os
from flask_login import current_user, login_required
from flask import Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, url_for

from core.database import db
from database.models.invoice import InvoiceRecord
from database.models.family.family_member import FamilyMember, FamilyRole
from database.services.CRUD.services import invoice_service
from forms.invoice_forms import normalize_invoice_num
from services.export_service import full_table, items_from_qr, read_items, to_csv, whole_category
from services.invoice_fields import to_iso_date, to_number
from services.invoice_service import InvoiceService
from services.stats_service import InvoiceFilter, filter_invoices, today
from utils.decorators import get_active_membership

invoice_bp = Blueprint("invoice", __name__, url_prefix="/invoice")

# 使用項目目錄下的 uploads 資料夾（解決 Windows /tmp 路徑問題）
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.path.join(PROJECT_DIR, 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)  # 確保資料夾存在

# 路由 1：負責「圖片上傳與辨識」，不負責存入資料庫
@invoice_bp.route('/', methods=['GET', 'POST'])
def index():
    return render_template('index.html')

@invoice_bp.route('/scan', methods=['POST'])
@login_required
def scan():
    if request.method == 'POST':
        img_file = request.files.get('file')
        if not img_file or img_file.filename == '':
            return jsonify({
            "success": False,
            "message": "未選擇圖片"
        }), 400

        try:
            result = InvoiceService.recognize(img_file)
            # 前端的日期與金額欄位需要標準格式，辨識不到時留空讓使用者填寫
            result["開立日期"] = to_iso_date(result.get("開立日期"))
            result["推算總金額"] = to_number(result.get("推算總金額"))
            if result.get("發票號碼") == "未偵測到":
                result["發票號碼"] = None
            # 什麼都沒讀到時，使用者仍可自己填寫
            result.setdefault("辨識方法", "手動輸入")
            result["明細"] = InvoiceService.describe(
                items_from_qr(result.get("77個字元後的資料")), result["推算總金額"], result.get("銷售額"),
                result.get("品項總筆數"), result.get("已讀右方QR"))
            if result.get("照片中發票數", 1) > 1:
                result["明細"]["提醒"].insert(
                    0, "照片裡不只一張發票，這裡只讀了其中一張，右邊 QR Code 的品項也沒有加入。請一次拍一張。")
            return jsonify(result)

        except ValueError as e:
            return jsonify({
                "success": False,
                "message": str(e)
            }), 400
        
        except Exception as e:
            print(f"❌ 發票辨識失敗: {e}")
            return jsonify({
                "success": False,
                "message": "發票辨識失敗，請稍後再試"
            }), 500

# 路由 2（新增）：前端確認無誤後，按下確認儲存，發送 POST 請求到這裡
@invoice_bp.route('/api/save_invoice', methods=['POST'])
@login_required
def save_invoice():
    """ 接收前端確認後的資料，並正式寫入 SQLAlchemy 資料庫 """
    try:
        # 從前端的 AJAX 請求中取得 JSON 資料
        data = request.get_json()
        if not data:
            return jsonify({"success": False, "message": "無效的發票資料"}), 400

        membership = get_active_membership()
        if membership and membership.family_role == FamilyRole.VIEWER:
            return jsonify({"success": False, "message": "唯讀家人不能新增發票"}), 403

        invoice_num = normalize_invoice_num(data.get("發票號碼"))
        invoice_date = to_iso_date(data.get("開立日期"))
        total_amount = to_number(data.get("推算總金額"))
        if not invoice_num or invoice_date is None or total_amount is None:
            return jsonify({"success": False, "message": "請填寫發票號碼、日期和總金額"}), 400
        duplicate = invoice_service.find_duplicate(current_user.id, invoice_num, invoice_date)
        if duplicate:
            message = "這張發票已經存過了"
            if duplicate.user_id != current_user.id:
                message = "家人已經存過這張發票，不用再存一次"
            return jsonify({"success": False, "message": message}), 409

        # 改用 SQLAlchemy ORM 語法將資料寫入
        new_record = InvoiceRecord(
            invoice_num=invoice_num,
            invoice_date=invoice_date,
            random_code=data.get("隨機碼"),
            sales_amount=data.get("銷售額"),
            total_amount=str(total_amount),
            buyer_invoice_num=data.get("買方統編"),
            seller_invoice_num=data.get("賣方統編"),
            aes_encode=data.get("AES加密"),
            after77_data=data.get("77個字元後的資料"),
            free_usage=data.get("營業人使用區"),
            item_count=data.get("品項筆數"),
            total_item_count=data.get("品項總筆數"),
            code_type=data.get("編碼類型"),
            items_detail=data.get("品項明細"),
            item_quantity=data.get("品項數量"),
            items_price=data.get("品項單價"),
            method=data.get("辨識方法", "QR Code"),
            user_id=current_user.id
        )

        db.session.add(new_record)
        db.session.commit()
        return jsonify({"success": True, "message": "發票紀錄儲存成功！",
                        "detail_url": url_for("invoice.invoice_detail", invoice_id=new_record.id)})

    except Exception as e:
        db.session.rollback()
        print(f"❌ 資料庫儲存失敗: {e}")
        return jsonify({"success": False, "message": f"資料庫儲存失敗: {e}"}), 500

@invoice_bp.route('/base', methods=['GET'])
def base_view():
    return render_template('base.html')

@invoice_bp.route('/upload', methods=['GET'])
@login_required
def upload_view():
    return render_template('upload.html')

@invoice_bp.route('/<int:invoice_id>', methods=['GET'])
@login_required
def invoice_detail(invoice_id):
    """ 已儲存發票的明細：記錄人本人或同一個家庭的成員才看得到 """
    invoice = invoice_service.get_by_id(invoice_id)
    if not invoice or invoice.is_deleted or not _can_view(invoice):
        abort(404)
    detail = InvoiceService.describe(
        read_items(invoice), invoice.total_amount, invoice.sales_amount, invoice.total_item_count)
    return render_template('invoice_detail.html', invoice=invoice, detail=detail,
                           whole_category=whole_category(invoice))

def _can_view(invoice):
    if invoice.user_id == current_user.id:
        return True
    membership = get_active_membership()
    return membership is not None and FamilyMember.query.filter_by(
        family_id=membership.family_id, user_id=invoice.user_id).first() is not None

@invoice_bp.route('/export.csv', methods=['GET'])
@login_required
def export_csv():
    """ 下載 CSV：看得到的發票整張表，條件和「全部發票」相同，沒有條件就是全部 """
    membership = get_active_membership()
    if membership and membership.family_role == FamilyRole.VIEWER:
        abort(403)
    criteria = InvoiceFilter.from_args(request.args)
    found, _ = filter_invoices(invoice_service.get_visible_invoices(current_user.id, membership), criteria)
    if not found:
        flash("沒有符合條件的發票，所以沒有下載檔案", "warning")
        return redirect(url_for("user.user_invoices", **criteria.to_args()) if membership else url_for("join.start"))
    period = f"{criteria.start or 'first'}_{criteria.end or today()}" if criteria.start or criteria.end else f"all_{today()}"
    return Response(
        to_csv(full_table([entry.invoice for entry, _ in found])),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=invoices_{period}.csv"},
    )

# ===== ↑↑↑↑↑ 前端路由 與 API 串接 ↑↑↑↑↑ =====
