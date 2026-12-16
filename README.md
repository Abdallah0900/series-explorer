# series-explorer

كتالوج مسلسلات قابل للبحث، بيتحدّث تلقائيًا من مصدره.

**الموقع:** https://abdallah0900.github.io/series-explorer/

## المكوّنات

| الملف | الوظيفة |
|---|---|
| `index.html` | الواجهة: بحث بالاسم، فلترة بالسنة والنوع، وترتيب. بتقرأ `data/catalog.json` مباشرة. |
| `importer.html` | صفحة استيراد/فحص الكتالوج. |
| `update_catalog.py` | سكربت بايثون بيسحب المسلسلات من المصدر ويبني `data/catalog.json` من غير تكرار. |
| `data/catalog.json` | الكتالوج الناتج (كل المسلسلات + عدد الحلقات + صورة + لينك). |
| `.github/workflows/update-catalog.yml` | GitHub Action بيشغّل السكربت كل يوم ٣:٠٠ صباحًا UTC، وكمان يدويًا. |

## تحديث الكتالوج

- **تلقائي:** الـAction بيشتغل يوميًا ويحدّث `data/catalog.json` لو فيه جديد.
- **يدوي:** تبويب **Actions** → **Update Series Catalog** → **Run workflow**.

## تشغيل محلي

```bash
pip install requests
python update_catalog.py
# بعدها افتح index.html في المتصفح (أو أي سيرفر محلي)
python -m http.server 8000
```

## ملاحظات

- الواجهة ثابتة (HTML/JS) ومش محتاجة أي backend.
- الكتالوج بيتبني من WordPress REST API الخاص بالمصدر، والمصدر نفسه مش تابع للمشروع.
