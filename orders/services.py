"""Business rules of Order Management.

Every change made from the screens goes through a function in this file, so the
rules hold even if someone calls the API directly. The BR- numbers refer to the
BRS documents in docs/brs (see docs/BUSINESS_RULES.md).
"""
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Sum
from django.utils import timezone

from . import forms
from . import models as m

NS, IP, CP = "ns", "ip", "cp"
MODULE_FIELDS = {"ob": "ob_status", "po": "po_status", "prod": "prod_status", "docs": "docs_status"}
CENT = Decimal("0.01")


# form দিয়ে ডাটা যাচাই; ভুল হলে একটা পরিষ্কার error message।
def clean(form_class, data):
    """Validate data with a form and raise one readable message on failure."""
    form = form_class(data)
    if not form.is_valid():
        field, errors = next(iter(form.errors.items()))
        label = form.fields[field].label if field in form.fields else field
        raise ValidationError(f"{label}: {errors[0]}")
    return form.cleaned_data


# নিয়ম: কোনো module-এ প্রথম ডাটা যোগ হলে Not Started থেকে In Progress হয়।
def auto_start(style, module):
    """A module moves from Not Started to In Progress when data is first added."""
    field = MODULE_FIELDS[module]
    if getattr(style, field) == NS:
        setattr(style, field, IP)
        style.save(update_fields=[field])


# নিয়ম: module-এর সব ডাটা মুছে গেলে status আবার Not Started।
def reset_if_empty(style, module, has_data):
    field = MODULE_FIELDS[module]
    if not has_data and getattr(style, field) != NS:
        setattr(style, field, NS)
        style.save(update_fields=[field])


# নিয়ম: user হাতে status বদলাতে পারে, তবে শুধু বৈধ module ও status।
@transaction.atomic
def set_module_status(style, module, status):
    if module not in MODULE_FIELDS or status not in m.ModuleStatus.values:
        raise ValidationError("Unknown status.")
    setattr(style, MODULE_FIELDS[module], status)
    style.save(update_fields=[MODULE_FIELDS[module]])


# ---------------------------------------------------------------- orders
# order ref-এর ফরম্যাট: RF-ORD-YYMM-NNN (সাল, মাস, ক্রমিক নম্বর)।
def _order_ref(number, day):
    return f"RF-ORD-{day:%y%m}-{number:03d}"


# New order ফর্মে পরের ref-এর preview; এতে নম্বর খরচ হয় না।
def next_order_ref(day=None):
    """Preview of the next reference: RF-ORD-YYMM-NNN."""
    counter = m.Counter.objects.filter(name="order").first()
    return _order_ref(counter.value if counter else 1, day or timezone.localdate())


# নিয়ম: order save করার সময় নম্বর নেওয়া হয়; নম্বর প্রতি মাসে নতুন করে শুরু হয় না, আবার ব্যবহারও হয় না।
def _take_order_ref():
    """Reserve a running number. It never restarts and is never reused."""
    counter, _ = m.Counter.objects.select_for_update().get_or_create(name="order")
    day = timezone.localdate()
    while m.Order.objects.filter(ref=_order_ref(counter.value, day)).exists():
        counter.value += 1
    ref = _order_ref(counter.value, day)
    counter.value += 1
    counter.save(update_fields=["value"])
    return ref


# নিয়ম: বড়/ছোট হাতের পার্থক্যে একই buyer দুইবার তৈরি হবে না।
def get_buyer(name):
    name = name.strip()
    return m.Buyer.objects.filter(name__iexact=name).first() or m.Buyer.objects.create(name=name)


# order তৈরি ও edit-এর নিয়ম।
@transaction.atomic
def save_order(data, order=None):
    d = clean(forms.OrderForm, data)
    # নিয়ম: ship date, order date-এর আগে হতে পারবে না।
    if d["ship"] < d["date"]:
        raise ValidationError("Ship date cannot be before the order date.")
    if order is None:
        order = m.Order(ref=_take_order_ref())
        # নিয়ম: নতুন order লিস্টের সবার উপরে থাকে।
        order.rank = (m.Order.objects.aggregate(x=Max("rank"))["x"] or 0) + 1
    # নিয়ম: accounting entry থাকলে currency বদলানো যাবে না।
    elif order.currency != d["currency"] and order.entries.exists():
        raise ValidationError("Currency cannot be changed after accounting entries exist.")
    order.buyer = get_buyer(d["buyer"])
    order.season, order.merchandiser = d["season"], d["merch"]
    order.order_date, order.ship_date = d["date"], d["ship"]
    order.currency, order.payment_terms = d["currency"], d["pay"]
    order.state, order.remarks = d["state"], d["remarks"]
    order.save()
    return order


# ---------------------------------------------------------------- styles
# style যোগ করার নিয়ম।
@transaction.atomic
def add_style(order, data):
    d = clean(forms.StyleForm, data)
    # নিয়ম: style no সব order মিলিয়ে unique।
    if m.Style.objects.filter(style_no__iexact=d["no"]).exists():
        raise ValidationError(f"Style no {d['no']} already exists")
    style = m.Style.objects.create(
        order=order, style_no=d["no"], description=d["name"], item=d["item"], fabric=d["fabric"],
        quantity=d["qty"], fob=d["fob"] or 0, colors=d["colors"])
    # নিয়ম: New order-এ style যোগ হলে order Running হয়।
    if order.state == m.Order.State.NEW:  # a New order with a style is Running
        order.state = m.Order.State.RUNNING
        order.save(update_fields=["state"])
    return style


# ---------------------------------------------------------------- operational bulletin
# নতুন worker-এর ID: আগের সর্বোচ্চ নম্বর + 1 (যেমন E-115)।
def _next_employee_code():
    numbers = [int(c[2:]) for c in m.Employee.objects.values_list("code", flat=True)
               if c.startswith("E-") and c[2:].isdigit()]
    return f"E-{max(numbers, default=100) + 1}"


# নিয়ম: worker count পূর্ণ সংখ্যা, 1 থেকে 50।
def _whole(value, default=1):
    if value in (None, ""):
        return default
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        raise ValidationError("Worker count must be a whole number.")
    if not number.is_finite() or number != int(number) or not 1 <= number <= 50:
        raise ValidationError("Worker count must be a whole number of at least 1.")
    return int(number)


# নিয়ম: অন্তত একজন worker, আর মোট count operation count-এর বেশি না। কম হলে চলে (unassigned থাকে)।
def _read_workers(data, need):
    """Workers plus an optional new employee. Their counts may not exceed the operation count."""
    workers, seen = [], set()
    rows = data.get("workers") or []
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ValidationError("The list of workers could not be read.")
    for row in rows:
        employee = m.Employee.objects.filter(code=row.get("id")).first()
        if employee is None:
            raise ValidationError("Unknown employee.")
        if employee.pk not in seen:
            seen.add(employee.pk)
            workers.append((employee, _whole(row.get("n"))))
    new_name = str(data.get("newemp") or "").strip()[:80]
    new_count = _whole(data.get("newn")) if new_name else 0
    if not workers and not new_name:
        raise ValidationError("Select at least one employee")
    total = sum(n for _, n in workers) + new_count
    if total > need:
        raise ValidationError(
            f"Workers add up to {total} but the operation count is {need}. Reduce a worker count.")
    if new_name:
        workers.append((m.Employee.objects.create(code=_next_employee_code(), name=new_name), new_count))
    return workers


# নিয়ম: assignment প্রতি তারিখ ও line-এর জন্য আলাদা; নতুন করে save করলে আগেরটা বদলে যায়।
def _set_roster(operation, day, line, workers):
    operation.assignments.filter(work_date=day, line=line).delete()
    m.Assignment.objects.bulk_create(
        m.Assignment(operation=operation, work_date=day, line=line, employee=e, count=n)
        for e, n in workers)


# নতুন operation ও তার worker একসাথে save হয়; OB status শুরু হয়।
@transaction.atomic
def add_operation(style, data):
    d = clean(forms.OperationForm, data)
    slot = clean(forms.WorkSlotForm, {"date": data.get("wdate"), "line": data.get("line")})
    workers = _read_workers(data, d["count"])
    operation = m.Operation.objects.create(
        style=style, name=d["op"], machine=d["m"], count=d["count"],
        smv=d["smv"] or 0, rate=d["rate"] or 0)
    _set_roster(operation, slot["date"], slot["line"], workers)
    auto_start(style, "ob")
    return operation


# OB table-এ একটা ঘর edit করা।
@transaction.atomic
def update_operation(operation, field, value):
    """Inline edit of one cell in the OB table."""
    current = {"op": operation.name, "m": operation.machine, "count": operation.count,
               "smv": operation.smv, "rate": operation.rate}
    if field not in current:
        raise ValidationError("This field cannot be edited.")
    d = clean(forms.OperationForm, {**current, field: value})
    # নিয়ম: কোনো তারিখ ও line-এ যতজন assign আছে, count তার নিচে নামানো যাবে না।
    if field == "count":
        busiest = (operation.assignments.values("work_date", "line")
                   .annotate(total=Sum("count")).order_by("-total").first())
        if busiest and d["count"] < busiest["total"]:
            raise ValidationError(
                f"Count cannot be less than {busiest['total']}: that many are assigned on "
                f"{busiest['line']}, {busiest['work_date']:%d %b %Y}. Reassign first.")
    operation.name, operation.machine, operation.count = d["op"], d["m"], d["count"]
    operation.smv, operation.rate = d["smv"] or 0, d["rate"] or 0
    operation.save()


# নিয়ম: শেষ operation মুছলে OB status Not Started।
@transaction.atomic
def delete_operation(operation):
    style = operation.style
    operation.delete()
    reset_if_empty(style, "ob", style.operations.exists())


# operation-এর count-এর মধ্যে worker assign করা।
@transaction.atomic
def assign_workers(operation, data):
    slot = clean(forms.WorkSlotForm, data)
    workers = _read_workers(data, operation.count)
    _set_roster(operation, slot["date"], slot["line"], workers)
    return len(workers)


# নিয়ম: আগের সর্বশেষ তারিখের সব line-এর assignment copy হয়; আগের তারিখ না থাকলে error।
@transaction.atomic
def copy_previous_day(style, data):
    """Copy all lines of the latest earlier work date onto the chosen date."""
    day = clean(forms.WorkSlotForm, {"date": data.get("date"), "line": m.LINES[0]})["date"]
    rows = m.Assignment.objects.filter(operation__style=style)
    previous = rows.filter(work_date__lt=day).aggregate(x=Max("work_date"))["x"]
    if previous is None:
        raise ValidationError("No earlier assignment to copy")
    for operation in style.operations.all():
        source = list(operation.assignments.filter(work_date=previous))
        if not source:
            continue
        operation.assignments.filter(work_date=day).delete()
        m.Assignment.objects.bulk_create(
            m.Assignment(operation=operation, work_date=day, line=a.line,
                         employee_id=a.employee_id, count=min(a.count, operation.count))
            for a in source)
    return previous


# ---------------------------------------------------------------- purchase orders
# একটা PO-র সব line; না থাকলে error। (আলাদা PO table নেই, po_number দিয়ে group হয়।)
def _lines_of(style, po_number):
    lines = list(style.po_lines.filter(po_number=po_number))
    if not lines:
        raise ValidationError(f"PO {po_number} was not found.")
    return lines


# বড়/ছোট হাতের পার্থক্য ধরা হয় না।
def _po_exists(style, po_number):
    return style.po_lines.filter(po_number__iexact=po_number).exists()


# নিয়ম: PO number style-এর মধ্যে unique। শুরুতে Lot-1, প্রথম color, quantity 0।
@transaction.atomic
def add_po(style, data):
    d = clean(forms.POForm, data)
    if _po_exists(style, d["po"]):
        raise ValidationError(f"PO {d['po']} already exists")
    last = style.po_lines.aggregate(x=Max("position"))["x"] or 0
    m.POLine.objects.create(
        style=style, po_number=d["po"], lot="Lot-1", color=style.colors.split(",")[0].strip()[:60],
        ship_date=d["ship"], position=last + 1)
    auto_start(style, "po")


# নিয়ম: নতুন lot অব্যবহৃত নম্বর পায়, আগের line-এর color ও ship date নেয়।
@transaction.atomic
def add_lot(style, po_number):
    lines = _lines_of(style, po_number)
    used = {line.lot.strip().lower() for line in lines}
    number = len(used) + 1
    while f"lot-{number}" in used:
        number += 1
    last = lines[-1]
    for later in style.po_lines.filter(position__gt=last.position):
        later.position += 1
        later.save(update_fields=["position"])
    m.POLine.objects.create(style=style, po_number=po_number, lot=f"Lot-{number}", color=last.color,
                            ship_date=last.ship_date, position=last.position + 1)


# নিয়ম: PO-র পরিবর্তন তার সব line-এ যায়; অন্য PO-র number নেওয়া যাবে না।
@transaction.atomic
def edit_po(style, old_number, data):
    d = clean(forms.POForm, data)
    lines = _lines_of(style, old_number)
    if d["po"].lower() != old_number.lower() and _po_exists(style, d["po"]):
        raise ValidationError(f"PO {d['po']} already exists")
    for line in lines:
        line.po_number, line.ship_date = d["po"], d["ship"]
        line.save(update_fields=["po_number", "ship_date"])


# নিয়ম: পুরো PO মুছলে, আর কোনো PO না থাকলে status Not Started।
@transaction.atomic
def remove_po(style, po_number):
    _lines_of(style, po_number)
    style.po_lines.filter(po_number=po_number).delete()
    reset_if_empty(style, "po", style.po_lines.exists())


# lot line edit; quantity ঋণাত্মক হতে পারবে না।
@transaction.atomic
def update_po_line(line, field, value):
    current = {"lot": line.lot, "color": line.color, "size": line.size, "qty": line.quantity}
    if field not in current:
        raise ValidationError("This field cannot be edited.")
    d = clean(forms.POLineForm, {**current, field: value})
    line.lot, line.color, line.size, line.quantity = d["lot"], d["color"], d["size"], d["qty"]
    line.save()


# নিয়ম: শেষ line মুছলে PO status Not Started।
@transaction.atomic
def delete_po_line(line):
    style = line.style
    line.delete()
    reset_if_empty(style, "po", style.po_lines.exists())


# ---------------------------------------------------------------- production and pay
# প্রতি stage-এর মোট উৎপাদন (Cutting, Sewing, Finishing, Packing)।
def stage_totals(style):
    totals = dict.fromkeys(m.STAGES, 0)
    for row in style.production.values("stage").annotate(total=Sum("quantity")):
        totals[row["stage"]] = row["total"]
    return totals


# Worker payment-এর হিসাব: pay = pieces × rate × worker count।
# যে অংশে worker নেই, সেটা unassigned হিসেবে থাকে।
def pay_breakdown(style, day, quantity, line):
    """Pieces x rate x worker count for every operation; unfilled count is left unassigned."""
    rows = []
    for operation in style.operations.all():
        assigned = 0
        for a in operation.assignments.filter(work_date=day, line=line):
            assigned += a.count
            rows.append(m.PayLine(
                employee_id=a.employee_id, operation_name=operation.name, line=line,
                pieces=quantity * a.count, amount=(quantity * operation.rate * a.count).quantize(CENT)))
        rest = operation.count - assigned
        if rest > 0:
            rows.append(m.PayLine(
                employee=None, operation_name=operation.name, line=line,
                pieces=quantity * rest, amount=(quantity * operation.rate * rest).quantize(CENT)))
    return rows


# নিয়ম: Sewing entry-র জন্য line, operation, আর ওই তারিখ ও line-এ প্রতিটা operation পুরো assign থাকতে হবে।
def _check_sewing(style, day, line):
    if not line:
        raise ValidationError("Select the line for sewing output.")
    operations = list(style.operations.all())
    if not operations:
        raise ValidationError("Add operations and employees in Operational Bulletin first.")
    missing = []
    for operation in operations:
        total = operation.assignments.filter(work_date=day, line=line).aggregate(x=Sum("count"))["x"] or 0
        if total < operation.count:
            missing.append(operation.name)
    if missing:
        raise ValidationError(
            f"Assign employees in Operational Bulletin for {line} on {day:%d %b %Y} first: "
            f"{', '.join(missing)}.")


# নিয়ম: entry না থাকলে Not Started; packing style quantity-তে পৌঁছালে Completed; নাহলে In Progress।
def _sync_production_status(style):
    totals = stage_totals(style)
    if not style.production.exists():
        style.prod_status = NS
    else:
        style.prod_status = CP if totals["Packing"] >= style.quantity else IP
    style.save(update_fields=["prod_status"])


# production entry যোগ করার নিয়ম।
@transaction.atomic
def add_production(style, data, user=""):
    raw_line = data.get("line")
    d = clean(forms.ProductionForm, {**data, "line": "" if raw_line == "—" else raw_line})
    if d["stage"] == "Sewing":
        _check_sewing(style, d["date"], d["line"])
    # ঐচ্ছিক নিয়ম (default বন্ধ): কোনো stage আগের stage-এর বেশি হতে পারবে না,
    # আর Cutting style quantity-র বেশি হতে পারবে না।
    if settings.ENFORCE_STAGE_LIMITS:
        totals = stage_totals(style)
        index = m.STAGES.index(d["stage"])
        limit = style.quantity if index == 0 else totals[m.STAGES[index - 1]]
        if totals[d["stage"]] + d["qty"] > limit:
            what = "the style quantity" if index == 0 else f"{m.STAGES[index - 1].lower()} output"
            raise ValidationError(f"{d['stage']} cannot exceed {what} ({limit:,} pcs).")
    entry = m.ProductionEntry.objects.create(
        style=style, date=d["date"], stage=d["stage"], line=d["line"], quantity=d["qty"], created_by=user)
    if d["stage"] == "Sewing":
        # নিয়ম: pay entry-র সময়ই save হয়; পরে rate বদলালেও পুরনো pay বদলায় না।
        rows = pay_breakdown(style, d["date"], d["qty"], d["line"])
        for row in rows:
            row.entry = entry
        m.PayLine.objects.bulk_create(rows)
    _sync_production_status(style)
    return entry


# নিয়ম: একটা তারিখের একটা stage-এর সব entry একসাথে মোছা হয় (pay সহ), তারপর status আবার হিসাব হয়।
@transaction.atomic
def remove_production(style, day, stage):
    day = clean(forms.WorkSlotForm, {"date": day, "line": m.LINES[0]})["date"]
    deleted, _ = style.production.filter(date=day, stage=stage).delete()
    if not deleted:
        raise ValidationError("No entries found for that date and stage.")
    _sync_production_status(style)


# ---------------------------------------------------------------- documents
# ফাইলের size পড়ার মতো করে দেখানো (KB বা MB)।
def size_label(size):
    return f"{size / 1e6:.1f} MB" if size > 1e6 else f"{max(1, round(size / 1e3))} KB"


# নিয়ম: প্রতিটা ফাইল সর্বোচ্চ MAX_UPLOAD_MB (10 MB)।
def check_uploads(files):
    limit = settings.MAX_UPLOAD_MB * 1024 * 1024
    for f in files:
        if f.size > limit:
            raise ValidationError(f"{f.name} is larger than {settings.MAX_UPLOAD_MB} MB.")


# নিয়ম: বৈধ category ও অন্তত একটা ফাইল লাগবে; uploader ও তারিখ রেকর্ড হয়।
@transaction.atomic
def upload_documents(style, category, files, user):
    if category not in m.DOC_CATEGORIES:
        raise ValidationError("Choose a document category.")
    if not files:
        raise ValidationError("Choose at least one file.")
    check_uploads(files)
    for f in files:
        m.StyleDocument.objects.create(
            style=style, category=category, name=f.name[:200], file=f,
            size_label=size_label(f.size), uploaded_by=user, uploaded_on=timezone.localdate())
    auto_start(style, "docs")
    return len(files)


# নিয়ম: record ও ফাইল দুটোই মোছে; শেষ ফাইল হলে docs status Not Started।
@transaction.atomic
def delete_document(document):
    style, stored = document.style, document.file
    document.delete()
    if stored:
        transaction.on_commit(lambda: stored.delete(save=False))
    reset_if_empty(style, "docs", style.documents.exists())


# ---------------------------------------------------------------- accounting
# নিয়ম: head name unique; sub head কমা দিয়ে দেওয়া যায়, duplicate বাদ যায়।
@transaction.atomic
def add_head(data):
    d = clean(forms.HeadForm, data)
    if m.AccountHead.objects.filter(name__iexact=d["name"]).exists():
        raise ValidationError(f"Head {d['name']} already exists")
    head = m.AccountHead.objects.create(name=d["name"], type=d["type"])
    seen = set()
    for sub in (s.strip()[:80] for s in d["subs"].split(",")):
        if sub and sub.lower() not in seen:
            seen.add(sub.lower())
            m.SubHead.objects.create(head=head, name=sub)
    return head


# accounting entry তৈরি ও edit-এর নিয়ম।
@transaction.atomic
def save_entry(order, data, files=(), remove=(), entry=None):
    d = clean(forms.EntryForm, data)
    head = m.AccountHead.objects.filter(pk=_pk(d["head"])).first()
    if head is None:
        raise ValidationError("Choose a head.")
    style = None
    if d["style"]:
        # নিয়ম: style দিলে সেটা এই order-এরই হতে হবে।
        style = order.styles.filter(pk=_pk(d["style"])).first()
        if style is None:
            raise ValidationError("The style does not belong to this order.")
    check_uploads(files)
    # An existing sub head is reused whatever its capitals; a new one is remembered.
    # নিয়ম: আগের sub head থাকলে সেটাই ব্যবহার হয়, নতুন হলে মনে রাখা হয়।
    sub = head.subheads.filter(name__iexact=d["sub"]).first() or m.SubHead.objects.create(head=head, name=d["sub"])
    entry = entry or m.AccountEntry(order=order)
    entry.head, entry.sub_head, entry.style = head, sub.name, style
    entry.date, entry.reference, entry.amount = d["date"], d["ref"], d["amt"]
    entry.status, entry.remarks = d["status"], d["remarks"]
    entry.save()
    for doc in entry.documents.filter(pk__in=[_pk(x) for x in remove]):
        _delete_entry_document(doc)
    for f in files:
        m.EntryDocument.objects.create(entry=entry, name=f.name[:200], file=f, size_label=size_label(f.size))
    return entry


# voucher-এর record ও ফাইল মোছে।
def _delete_entry_document(doc):
    stored = doc.file
    doc.delete()
    if stored:
        transaction.on_commit(lambda: stored.delete(save=False))


# নিয়ম: entry মুছলে তার সব ফাইলও মুছে যায়।
@transaction.atomic
def delete_entry(entry):
    for doc in entry.documents.all():
        _delete_entry_document(doc)
    entry.delete()


# স্ক্রিনের id (যেমন h12) থেকে database id (12) বের করা।
def _pk(value):
    """Turn a screen id such as 'h12' into the number 12."""
    text = str(value).lstrip("ohsa")
    return int(text) if text.isdigit() else 0