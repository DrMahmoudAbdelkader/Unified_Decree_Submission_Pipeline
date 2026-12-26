# -*- coding: utf-8 -*-
"""Treatment plan -> catalog record -> standard group. Pure functions.
The first matching rule wins, so the order matters. Exceptions for one plan go in the table decree_plan_group_overrides
(editable from the module); new wording of a whole family goes in RULES."""
import re

GROUPS = {'icu': 'العناية المركزة', 'bmt': 'زرع النخاع', 'scan': 'الأشعة والمسح الذرى', 'pathology_lab': 'الباثولوجى والتحاليل',
          'targeted_oral': 'علاج موجه (أقراص)', 'targeted_iv': 'علاج موجه (حقن)', 'immunotherapy': 'علاج مناعى', 'hormonal': 'علاج هرمونى',
          'chemotherapy': 'علاج كيماوى', 'radiotherapy': 'علاج إشعاعى', 'surgery': 'جراحات', 'procedure': 'تدخلات وتركيبات وعينات',
          'supportive': 'علاج تدعيمى وتلطيفى', 'oncology_drug_other': 'علاج دوائى غير محدد', 'workup': 'أبحاث ومتابعة', 'unclassified': 'غير مصنف'}

_D = str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹', '01234567890123456789')
_A = str.maketrans({'أ': 'ا', 'إ': 'ا', 'آ': 'ا', 'ى': 'ي', 'ة': 'ه', 'ک': 'ك', 'ی': 'ي', 'ـ': None})
_CODE = re.compile(r'(?:كود\s*)?[\[\(]?\s*(?<!\d)(\d{4,5})\s*[\]\)]?\s*$')

def norm(t):
    return ' '.join(str(t or '').translate(_D).translate(_A).split()).lower()

def split_plan(t):
    """'اشعه مقطعيه [10851]' and 'اشعه مقطعيه 10851' -> ('اشعه مقطعيه', '10851')"""
    s = norm(t); code = ''
    m = _CODE.search(s)
    if m: code, s = m.group(1), s[:m.start()]
    return s.strip(' -،,([:'), code

def plan_key(t):
    name, code = split_plan(t)
    return f'{name}|{code}'[:400]

def build_catalog(rows):
    """rows of decree_treatment_plans -> lookups. The catalog is only read: no plan is ever created."""
    by_full, by_code, by_name = {}, {}, {}
    rows = sorted(rows, key=lambda r: (str(r.get('is_active')).lower() != 'true', int(r.get('id') or 0)))
    for r in rows:
        code = str(r.get('website_protocol_code') or '').strip()
        for col in ('website_submission_treatment_plan', 'mdt_treatment_plan_text'):
            name, c = split_plan(r.get(col)); c = c or code
            if not name: continue
            by_full.setdefault((name, c), r); by_name.setdefault(name, {})[c] = r
        if code: by_code.setdefault(code, r)
    return by_full, by_code, by_name

def match_plan(text, catalog):
    """-> (catalog row or None, code, how): name_code > code > unique name > none"""
    by_full, by_code, by_name = catalog
    name, code = split_plan(text)
    if code and (name, code) in by_full: return by_full[(name, code)], code, 'name_code'
    if code and code in by_code: return by_code[code], code, 'code'
    if not code and len(by_name.get(name, {})) == 1:
        c, r = next(iter(by_name[name].items())); return r, c, 'name'
    return None, code, 'none'

def _rx(*parts): return re.compile('|'.join(parts))

RULES = [
    ('icu', _rx(r'رعايه مركزه', r'العنايه المركزه', r'رعايه مشدده', r'\bicu\b')),
    ('bmt', _rx(r'زرع (ال)?نخاع', r'زراعه (ال)?نخاع', r'خلايا جذعيه', r'\bbmt\b')),
    ('pathology_lab', _rx(r'تحليل', r'تحاليل', r'صبغات مناعيه', r'صوره دم', r'وظايف|وظائف', r'دلالات', r'\bfish\b', r'\bpcr\b', r'ابحاث وعينه', r'مراجعه (شرايح|عينه)')),
    ('procedure', _rx(r'اخذ عينه', r'\bبذل', r'تركيب', r'واير', r'بورت', r'قسطره', r'انبوبه', r'حقن تحت', r'دعامه', r'تردد حراري')),
    ('surgery', _rx(r'استئصال', r'جراح(ي|يه)\b', r'تدخل جراحي', r'منظار', r'استكشاف', r'ترقيع', r'\bبتر\b')),
    ('radiotherapy', _rx(r'كيماوي واشعاعي'), ),
    ('scan', _rx(r'اشعه', r'رنين', r'ماموجرام', r'سونار', r'مسح ذري', r'دوبلر', r'ايكو', r'بوزيتر', r'\bpet\b', r'رسم قلب', r'كود الاشعه', r'مقطعي', r'\bmri\b', r'\bct\b', r'\bus\b')),
    ('targeted_oral', _rx(r'ايبرنس', r'بالبوسيكليب', r'palbociclib', r'ريبوسيكليب', r'كيسكالي', r'ribociclib', r'ابيماسيكليب', r'abemaciclib', r'[a-z]+(tinib|ciclib|parib)\b', r'(تينيب|سيكليب|باريب)\b', r'ايفيروليمس', r'everolimus', r'لينفيما', r'تاسيجنا', r'جليفيك', r'تايكرب')),
    ('immunotherapy', _rx(r'كيترودا', r'بمبروليزوماب', r'pembrolizumab', r'نيفولوماب', r'nivolumab', r'اوبديفو', r'اتيزوليزوماب', r'atezolizumab', r'دورفالوماب', r'durvalumab', r'ايبيليموماب', r'مناعي')),
    ('supportive', _rx(r'وقايه العظام', r'زوميتا', r'زوليدرون', r'zoledron', r'دينوسوماب', r'denosumab')),
    ('targeted_iv', _rx(r'تراستوزوماب', r'trastuzumab', r'بيرتوزوماب', r'pertuzumab', r'فيسجو', r'phesgo', r'هيرسبتين', r'هيرسيبتن', r'erbitux', r'herceptin', r'كادسيلا', r'انهيرتو', r'[a-z]+mab\b', r'(زوماب|سيماب|ليموماب)', r'افاستن', r'مابثيرا', r'ايربيتكس', r'بورتيزوميب', r'علاج موجه')),
    ('hormonal', _rx(r'هرمون', r'فيمارا', r'ليتروزول', r'انستروزول', r'اريميدكس', r'اروماسين', r'تاموكسيفين', r'فازو?لودكس', r'فازو?لادكس', r'فولفسترانت', r'زولاديكس', r'ديكابيبتيل', r'ابيراترون', r'انزالوتاميد')),
    ('chemotherapy', _rx(r'كيماوي', r'كيميا(ئي|يي)', r'تاكسول', r'تاكسوتير', r'دوسيتاكسيل', r'باكليتاكسيل', r'\bac\b', r'كاربوبلاتين', r'سيسبلاتين', r'نافلبين', r'جيمزار', r'زيلودا', r'فولفوكس', r'فولفيري', r'folf', r'capecitabine', r'\b(r-)?chop\b', r'caelyx', r'كايليكس', r'هيدرا\b', r'gemcitabine', r'vinorelbine', r'oxaliplatin', r'doxorubicin', r'carboplatin', r'cisplatin')),
    ('radiotherapy', _rx(r'اشعاع', r'جاما نايف')),
    ('supportive', _rx(r'تدعيم', r'تلطيف', r'نقل دم', r'مسكنات', r'علاج الالم', r'مضادات القئ')),
    ('workup', _rx(r'مزيد من الابحاث', r'ابحاث', r'متابعه', r'مبادره رييس|مبادره رئيس')),
]
# when the wording says nothing: the catalog record, then SMC's own procedure type
BY_CATALOG = {'scan': 'scan', 'pathology': 'pathology_lab', 'radiotherapy': 'radiotherapy', 'surgery': 'surgery', 'intervention': 'procedure', 'medication': 'oncology_drug_other'}
BY_PROCEDURE = [('رعايه', 'icu'), ('زرع', 'bmt'), ('جراح', 'surgery'), ('اشعاع', 'radiotherapy'), ('دوايي|دوائي|علاج مبادره', 'oncology_drug_other'), ('ابحاث', 'workup')]

def classify(text, procedure_type='', catalog_row=None, overrides=None):
    key = plan_key(text)
    if overrides and key in overrides: return overrides[key]
    cat = (catalog_row or {}).get('default_request_category')
    # a plan with a known code is judged by its own words and by the catalog's words for that code
    for t in (norm(text), norm((catalog_row or {}).get('website_submission_treatment_plan'))):
        for group, rx in RULES:
            if group != 'workup' and t and rx.search(t): return group
    if cat in BY_CATALOG: return BY_CATALOG[cat]
    if any(RULES[-1][1].search(t) for t in (norm(text),) if t): return 'workup'
    p = norm(procedure_type)
    for pattern, group in BY_PROCEDURE:
        if re.search(pattern, p): return group
    return 'unclassified'
