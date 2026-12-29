"""مثال حقيقي لكل ملف الشات بيعمله: مستند وورد وعرض بوربوينت.

    python scripts/document_examples.py /tmp/examples

The two files are built by app/documents.py exactly as the chat builds them, so
this is the quickest way to look at the layout (and to check that both open in
Word and PowerPoint) after a change to the builders.
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app import documents  # noqa: E402

DOC = {
    "title": "الحملة الفرنسية على مصر",
    "subtitle": "ملخص للصف الثالث الثانوي — الفصل الأول",
    "blocks": [
        {"type": "heading", "text": "مقدمة"},
        {
            "type": "paragraph",
            "text": (
                "خرجت الحملة الفرنسية من تولون في مايو ١٧٩٨ بقيادة نابليون بونابرت، "
                "ووصلت إلى الإسكندرية في يوليو من نفس السنة، وكان هدفها الأساسي "
                "قطع طريق الهند على إنجلترا."
            ),
        },
        {"type": "heading", "text": "أسباب الحملة"},
        {
            "type": "bullets",
            "items": [
                "قطع طريق الهند على إنجلترا وضرب تجارتها.",
                "السيطرة على البحر المتوسط وموانيه.",
                "محاولة إيجاد مستعمرة في الشرق تعوّض فرنسا عن مستعمراتها.",
            ],
        },
        {"type": "heading", "text": "أهم المواقع"},
        {
            "type": "table",
            "headers": ["السنة", "الموقع", "النتيجة"],
            "rows": [
                ["١٧٩٨", "شبراخيت", "انتصار الفرنسيين"],
                ["١٧٩٨", "إمبابة", "دخول الفرنسيين القاهرة"],
                ["١٨٠١", "أبو قير", "هزيمة الفرنسيين أمام الإنجليز"],
            ],
        },
        {"type": "heading", "text": "خطوات مهمة"},
        {
            "type": "numbers",
            "items": [
                "إنشاء ديوان القاهرة للشورى.",
                "إصدار صحيفتين: الحوادث المصرية والتجريت الفرنسي.",
                "اكتشاف حجر رشيد على يد ضباط الحملة.",
            ],
        },
        {
            "type": "paragraph",
            "text": (
                "وفي النهاية خرجت الحملة من مصر سنة ١٨٠١ بعد هزيمتها أمام الإنجليز، "
                "وتولّى محمد علي حكم البلاد بعدها في ١٨٠٥."
            ),
        },
    ],
}

DECK = {
    "title": "الحملة الفرنسية على مصر",
    "subtitle": "عرض قصير — الصف الثالث الثانوي",
    "slides": [
        {
            "title": "ليه عملت فرنسا الحملة؟",
            "bullets": [
                "قطع طريق الهند على إنجلترا.",
                "السيطرة على البحر المتوسط.",
                "إيجاد مستعمرة تعوّض فرنسا عن مستعمراتها.",
            ],
            "notes": "ابدأ بالخريطة وبيّن الطريق من تولون للإسكندرية.",
        },
        {
            "title": "أهم المواقع",
            "bullets": [
                "شبراخيت — انتصار الفرنسيين.",
                "إمبابة — دخول القاهرة.",
                "أبو قير — هزيمة الفرنسيين.",
            ],
        },
        {
            "title": "الخلاصة",
            "bullets": [
                "الحملة استمرت ثلاث سنين تقريبًا.",
                "خرجت من مصر سنة ١٨٠١.",
                "مهدت لظهور محمد علي بعدها.",
            ],
        },
    ],
}


def main() -> int:
    target = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/document-examples")
    target.mkdir(parents=True, exist_ok=True)

    doc = documents.normalise_doc(DOC, "مستند")
    docx_path = target / "مثال-مستند.docx"
    docx_path.write_bytes(documents.build_docx(doc))

    deck = documents.normalise_deck(DECK, "عرض")
    pptx_path = target / "مثال-عرض.pptx"
    pptx_path.write_bytes(documents.build_pptx(deck))

    print(docx_path, docx_path.stat().st_size)
    print(pptx_path, pptx_path.stat().st_size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
