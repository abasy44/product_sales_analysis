import io
import re
import hashlib

import pandas as pd
import streamlit as st
import google.generativeai as genai

st.set_page_config(page_title="نظام هندسة الإيرادات", layout="wide")

api_key = st.secrets.get("GEMINI_API_KEY")

# ============================================
# أدوات التطبيع والمطابقة
# ============================================

def norm(text) -> str:
    """توحيد النص عشان المقارنة: حروف صغيرة، مسافات، ي/ى، ة/ه، أ/إ/آ."""
    t = str(text).strip().lower()
    t = re.sub(r"\s+", " ", t)
    t = (t.replace("ى", "ي").replace("ة", "ه")
          .replace("أ", "ا").replace("إ", "ا").replace("آ", "ا"))
    return t


SYNONYMS = {
    "Product":  ["product", "item", "name", "الصنف", "المنتج", "اسم الصنف", "اسم المنتج", "البند"],
    "Quantity": ["quantity", "qty", "الكمية", "العدد", "كمية"],
    "Price":    ["price", "unit price", "selling price", "سعر الوحدة", "سعر البيع",
                 "السعر", "سعر القطعة", "سعر"],
    "Cost":     ["cost", "unit cost", "buying price", "سعر الشراء", "التكلفة",
                 "تكلفة", "سعر التكلفة", "سعر الجملة"],
    "Date":     ["date", "التاريخ", "تاريخ", "تاريخ البيع"],
}
LABELS = {
    "Product": "الصنف / المنتج",
    "Quantity": "الكمية",
    "Price": "سعر البيع (للوحدة)",
    "Cost": "سعر الشراء / التكلفة (للوحدة)",
    "Date": "التاريخ",
}
REQUIRED = ["Price", "Cost"]
NONE_OPTION = "— لا يوجد —"


def detect_columns(columns) -> dict:
    """مطابقة تلقائية: يرجع {الاسم القياسي: اسم العمود الأصلي}."""
    mapping = {}
    normed = {c: norm(c) for c in columns}
    for std, names in SYNONYMS.items():
        wanted = {norm(n) for n in names}
        for col, nc in normed.items():
            if nc in wanted and col not in mapping.values():
                mapping[std] = col
                break
    return mapping


def to_number(series: pd.Series) -> pd.Series:
    """يحوّل أي عمود لأرقام: يشيل 'جنيه' والفواصل ويقبل الأرقام العربية."""
    s = series.astype(str).str.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬", "0123456789.,"))
    s = s.str.replace(",", "", regex=False)
    s = s.str.replace(r"[^\d.\-]", "", regex=True)
    return pd.to_numeric(s, errors="coerce")


def to_date(series: pd.Series) -> pd.Series:
    """يتعامل مع تواريخ بصيغ مختلفة: ISO و dd/mm/yyyy وتواريخ إكسل الأصلية."""
    def one(v):
        if pd.isna(v):
            return pd.NaT
        if isinstance(v, (pd.Timestamp,)) or hasattr(v, "year"):
            return pd.Timestamp(v)
        s = str(v).strip()
        if re.match(r"^\d{4}-\d{1,2}-\d{1,2}", s):
            return pd.to_datetime(s, errors="coerce")
        return pd.to_datetime(s, errors="coerce", dayfirst=True)
    return series.map(one)


# ============================================
# قراءة الملف
# ============================================

@st.cache_data
def load_raw(file_bytes: bytes, file_name: str) -> pd.DataFrame:
    bio = io.BytesIO(file_bytes)
    if file_name.lower().endswith((".xlsx", ".xls")):
        df = pd.read_excel(bio)
    else:
        try:
            df = pd.read_csv(bio, encoding="utf-8-sig")
        except UnicodeDecodeError:
            bio.seek(0)
            df = pd.read_csv(bio, encoding="cp1256")
    df.columns = [str(c).strip() for c in df.columns]
    return df.dropna(how="all")


# ============================================
# التنضيف والإثراء
# ============================================

def clean_and_enrich(raw: pd.DataFrame, mapping: dict):
    """mapping: {الاسم القياسي: اسم العمود الأصلي}. يرجع (df, تقرير جودة البيانات)."""
    rename = {orig: std for std, orig in mapping.items()}
    report = {"rows_in": len(raw)}

    # حذف الصفوف المكررة تماماً (على الصف الكامل، مش على الأعمدة المختارة بس)
    deduped = raw.drop_duplicates()
    report["duplicates"] = len(raw) - len(deduped)
    df = deduped[list(rename)].rename(columns=rename).copy()

    df["Price"] = to_number(df["Price"])
    df["Cost"] = to_number(df["Cost"])

    if "Quantity" in df.columns:
        df["Quantity"] = to_number(df["Quantity"])
        report["missing_qty"] = int(df["Quantity"].isna().sum())
    else:
        df["Quantity"] = 1
        report["missing_qty"] = 0
    report["qty_assumed_one"] = "Quantity" not in mapping

    # صفوف غير صالحة: مفيش سعر أو مفيش كمية (زي سطر الملاحظات)
    bad = df["Price"].isna() | df["Quantity"].isna()
    report["dropped_invalid"] = int(bad.sum())
    df = df[~bad].copy()

    if "Product" in df.columns:
        df["Product"] = (df["Product"].astype(str)
                         .str.strip().str.replace(r"\s+", " ", regex=True)
                         .str.replace("ى", "ي").str.replace("ة", "ه"))
        # توحيد الاختلافات في المسافات ("باوربانك" = "باور بانك") بأكتر شكل متكرر
        compact = df["Product"].str.replace(" ", "", regex=False)
        canon = df.groupby(compact)["Product"].agg(lambda s: s.value_counts().idxmax())
        df["Product"] = compact.map(canon)
    if "Date" in df.columns:
        df["Date"] = to_date(df["Date"])
        report["bad_dates"] = int(df["Date"].isna().sum())

    df["Revenue"] = df["Price"] * df["Quantity"]
    df["Total_Cost"] = df["Cost"] * df["Quantity"]
    df["Profit"] = df["Revenue"] - df["Total_Cost"]          # NaN لو التكلفة ناقصة
    df["Margin_%"] = (df["Profit"] / df["Revenue"] * 100).where(df["Revenue"] != 0).round(2)

    report["missing_cost"] = int(df["Cost"].isna().sum())
    report["rows_out"] = len(df)
    return df.reset_index(drop=True), report


def build_summary(df: pd.DataFrame) -> dict:
    with_cost = df.dropna(subset=["Cost"])
    rev_all = float(df["Revenue"].sum())
    rev_c = float(with_cost["Revenue"].sum())
    profit = float(with_cost["Profit"].sum())
    return {
        "total_revenue": round(rev_all, 2),
        "total_profit": round(profit, 2),
        "margin_pct": round(profit / rev_c * 100, 2) if rev_c else 0.0,
        "operations": int(len(df)),
        "loss_ops": int((with_cost["Profit"] < 0).sum()),
        "units": float(df["Quantity"].sum()),
    }


def product_table(df: pd.DataFrame) -> pd.DataFrame:
    with_cost = df.dropna(subset=["Cost"])
    g = df.groupby("Product").agg(Quantity=("Quantity", "sum"), Revenue=("Revenue", "sum"))
    gp = with_cost.groupby("Product").agg(Profit=("Profit", "sum"),
                                          Rev_c=("Revenue", "sum"))
    t = g.join(gp, how="left")
    t["Margin_%"] = (t["Profit"] / t["Rev_c"] * 100).round(1)
    t["Profit_share_%"] = (t["Profit"] / t["Profit"].sum() * 100).round(1)
    return t.drop(columns="Rev_c").sort_values("Profit", ascending=False)


def local_insights(t: pd.DataFrame) -> list:
    """استنتاجات بسيطة بدون AI — بتتحسب من الأرقام مباشرة."""
    out = []
    by_qty = t["Quantity"].idxmax()
    by_profit = t["Profit"].idxmax()
    if by_qty != by_profit:
        out.append(f"**{by_qty}** هو الأكتر مبيعاً بالكمية ({t.loc[by_qty,'Quantity']:g} قطعة)، "
                   f"لكن **{by_profit}** هو الأكتر ربحاً ({t.loc[by_profit,'Profit']:,.0f} ج.م).")
    big = t[(t["Revenue"] >= t["Revenue"].quantile(0.75)) & (t["Margin_%"] < 15)]
    for name, r in big.iterrows():
        out.append(f"**{name}**: إيراده كبير ({r['Revenue']:,.0f} ج.م) لكن هامشه ضعيف "
                   f"({r['Margin_%']}%) — راجع التسعير أو الخصومات.")
    hidden = t[(t["Margin_%"] >= 50) & (t["Quantity"] <= t["Quantity"].median())]
    for name, r in hidden.iterrows():
        out.append(f"**{name}**: هامشه عالي ({r['Margin_%']}%) ومبيعاته قليلة — فرصة تزود تسويقه.")
    return out


# ============================================
# Gemini
# ============================================

@st.cache_data(ttl=3600)
def get_gemini_insight(summary: dict, top_products: str) -> str:
    if not api_key:
        return "المفتاح غير متاح"
    prompt = f"""
    بصفتك خبير تحليل إيرادات متخصص في المحلات الصغيرة في مصر،
    حلل الأرقام دي وقدم تقرير عملي باللهجة المصرية:

    - إجمالي الإيراد: {summary['total_revenue']:,} ج.م
    - إجمالي الربح: {summary['total_profit']:,} ج.م
    - متوسط هامش الربح: {summary['margin_pct']}%
    - عدد العمليات: {summary['operations']}
    - عمليات بخسارة: {summary['loss_ops']}

    ملخص الأصناف (الكمية / الإيراد / الربح / الهامش):
    {top_products}

    المطلوب:
    ١. تشخيص سريع لأهم ٣ مشاكل في الأرقام
    ٢. نصيحة عملية واحدة لزيادة الربح الشهر الجاي
    ٣. تحذير واحد لو في خطر على الكاش فلو
    اعتمد على الأرقام اللي فوق بس، ولو في شيء مش واضح قول كده.
    """
    try:
        genai.configure(api_key=api_key)
        model = genai.GenerativeModel("gemini-2.5-flash")
        return model.generate_content(prompt).text
    except Exception as e:
        return f"تعذّر الاتصال بالمستشار الذكي: {e}"


# ============================================
# الواجهة
# ============================================

def column_picker(raw: pd.DataFrame, file_hash: str) -> dict:
    auto = detect_columns(raw.columns)
    missing_req = [c for c in REQUIRED if c not in auto]
    options = [NONE_OPTION] + list(raw.columns)
    chosen = {}

    with st.expander("🧩 مطابقة الأعمدة (راجعها لو في حاجة غلط)", expanded=bool(missing_req)):
        if missing_req:
            st.warning("مش قادر أتعرف على بعض الأعمدة الأساسية. اختارها من ملفك:")
        for std in ["Product", "Quantity", "Price", "Cost", "Date"]:
            idx = options.index(auto[std]) if std in auto else 0
            pick = st.selectbox(LABELS[std] + (" *" if std in REQUIRED else ""),
                                options, index=idx, key=f"map_{std}_{file_hash}")
            if pick != NONE_OPTION:
                chosen[std] = pick

    if any(c not in chosen for c in REQUIRED):
        st.info("اختار عمود السعر وعمود التكلفة عشان نكمل.")
        st.stop()
    if len(set(chosen.values())) < len(chosen):
        st.error("اخترت نفس العمود لأكتر من خانة. راجع الاختيارات.")
        st.stop()
    return chosen


def merge_ui(df: pd.DataFrame, file_hash: str) -> pd.DataFrame:
    """يسمح للمستخدم بدمج أسماء أصناف مكتوبة بأشكال مختلفة."""
    key = f"merges_{file_hash}"
    merges = st.session_state.setdefault(key, {})
    names = sorted(df["Product"].unique())
    with st.expander(f"🔗 دمج أسماء أصناف متشابهة ({len(names)} اسم)"):
        st.caption("لو نفس الصنف مكتوب بأكتر من شكل، اختارهم هنا وادمجهم.")
        picked = st.multiselect("الأسماء اللي تتدمج", names, key=f"ms_{file_hash}_{len(merges)}")
        if len(picked) >= 2:
            target = st.selectbox("الاسم النهائي", picked, key=f"tg_{file_hash}_{len(merges)}")
            if st.button("دمج"):
                for n in picked:
                    merges[n] = target
                st.rerun()
        if merges and st.button("إلغاء كل الدمج"):
            merges.clear()
            st.rerun()
    return df.assign(Product=df["Product"].replace(merges)) if merges else df


def main():
    st.title("📊 مستشار الإيرادات والأتمتة الذكي")
    st.markdown("---")

    uploaded = st.file_uploader("ارفع ملف سجل العمليات (Excel/CSV)",
                                type=["xlsx", "xls", "csv"])
    if not uploaded:
        return

    try:
        file_bytes = uploaded.read()
        file_hash = hashlib.md5(file_bytes).hexdigest()
        raw = load_raw(file_bytes, uploaded.name)

        mapping = column_picker(raw, file_hash)
        df, rep = clean_and_enrich(raw, mapping)

        if df.empty:
            st.error("مفيش صفوف صالحة بعد التنضيف. تأكد من اختيار الأعمدة الصح.")
            return

        # ─── جودة البيانات ───
        notes = []
        if rep["duplicates"]:
            notes.append(f"تم حذف {rep['duplicates']} صف مكرر")
        if rep["dropped_invalid"]:
            notes.append(f"تم تجاهل {rep['dropped_invalid']} صف بدون سعر أو كمية")
        if rep["missing_cost"]:
            notes.append(f"{rep['missing_cost']} صف بدون سعر شراء (محسوب في الإيراد، مش في الربح)")
        if rep.get("bad_dates"):
            notes.append(f"{rep['bad_dates']} تاريخ غير مفهوم")
        if rep["qty_assumed_one"]:
            notes.append("مفيش عمود كمية، افترضنا كل صف = قطعة واحدة (الأرقام ممكن تكون أقل من الحقيقي)")
        if notes:
            with st.expander(f"🧹 ملاحظات على جودة البيانات ({len(notes)})"):
                for n in notes:
                    st.write("• " + n)
        st.caption(f"تم تحليل {rep['rows_out']} صف من أصل {rep['rows_in']}")

        if "Product" in df.columns:
            df = merge_ui(df, file_hash)

        s = build_summary(df)

        # ─── KPIs ───
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("إجمالي الإيراد", f"{s['total_revenue']:,.0f} ج.م")
        c2.metric("إجمالي الربح", f"{s['total_profit']:,.0f} ج.م")
        c3.metric("متوسط الهامش", f"{s['margin_pct']}%")
        c4.metric("عمليات بخسارة", f"{s['loss_ops']}")

        # ─── تحليل الأصناف ───
        top_txt = ""
        if "Product" in df.columns:
            st.divider()
            st.subheader("🏆 تحليل الأصناف")
            t = product_table(df)
            top_txt = "\n".join(
                f"- {n}: {r.Quantity:g} قطعة / {r.Revenue:,.0f} / {r.Profit:,.0f} / {r['Margin_%']}%"
                for n, r in t.head(10).iterrows())
            for line in local_insights(t):
                st.info(line)
            st.dataframe(t, use_container_width=True)
            st.bar_chart(t["Profit"])

        # ─── الوقت ───
        if "Date" in df.columns and df["Date"].notna().any():
            st.divider()
            st.subheader("📅 الربح الأسبوعي")
            d = df.dropna(subset=["Date", "Profit"]).copy()
            d["Week"] = d["Date"].dt.to_period("W").dt.start_time
            weekly = d.groupby("Week")["Profit"].sum()
            best = weekly.idxmax()
            st.metric("أقوى أسبوع", f"بداية من {best:%d/%m/%Y}", f"ربح {weekly[best]:,.0f} ج.م")
            st.line_chart(weekly)

        # ─── Gemini ───
        st.divider()
        if st.button("✨ اطلب تحليل المستشار الذكي"):
            if api_key:
                with st.spinner("جاري التحليل..."):
                    insight = get_gemini_insight(s, top_txt)
                st.success("💡 رؤية المستشار:")
                st.write(insight)
                st.session_state["last_insight"] = insight
            else:
                st.error("المفتاح غير متاح.")
        elif "last_insight" in st.session_state:
            st.info("💡 آخر تحليل:")
            st.write(st.session_state["last_insight"])

        st.write("بيانات السجل بعد التنضيف:")
        st.dataframe(df)

    except Exception as e:
        st.error(f"حدث خطأ: {e}")

    if not api_key:
        st.warning("⚠️ يرجى إضافة GEMINI_API_KEY في إعدادات Secrets.")


if __name__ == "__main__":
    main()
