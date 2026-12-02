"""Narrow supported grammar; everything else goes to review, never publication."""
import re
from dataclasses import asdict
from decimal import Decimal
from normalizer import normalize

FIELDS = {
    'loan_amount': (r'loan amount', 'money'),
    'annual_income': (r'annual (?:family |household )?income', 'money'),
    'processing_fee': (r'processing fee', 'money'),
    'interest_rate': (r'interest rate', 'percentage'),
    'subsidy_rate': (r'subsidy rate', 'percentage'),
    'landholding': (r'land\s*holding', 'land'),
}
OPS = {
    'lte': r'(?:must not exceed|shall not exceed|not more than|at most|up to|maximum(?: of)?)',
    'gte': r'(?:at least|not less than|minimum(?: of)?)',
    'lt': r'(?:less than|below)',
    'gt': r'(?:more than|above)',
    'eq': r'(?:is|shall be|must be)',
}

def compile_rules(text):
    rules, review = [], []
    entities = normalize(text)
    # Deliberately accept only whole, single-fact sentences with explicit field and operator.
    for sentence in re.finditer(r'[^\n;]+?(?:[.!?](?=\s|$)|$|(?=;|\n))', text):
        start,end = sentence.span()
        clause = sentence.group().strip().rstrip('.').strip()
        hits = [e for e in entities if start <= e.start and e.end <= end]
        if len(hits) != 1:
            if clause:
                review.append({'evidence': sentence.group(), 'reason':'Expected exactly one numerical fact'})
            continue
        e = hits[0]
        if e.error or e.unit in ('USD','unspecified_currency','bigha'):
            review.append({'evidence':sentence.group(),'reason':e.error or 'Unsupported or ambiguous unit'})
            continue
        found = None
        for field,(field_pattern,kind) in FIELDS.items():
            if kind != e.kind:
                continue
            for op,op_pattern in OPS.items():
                pattern = rf'(?:the\s+)?{field_pattern}\s+(?:is\s+)?{op_pattern}\s+{re.escape(e.raw)}'
                if re.fullmatch(pattern,clause,re.I):
                    found = {'field':field,'operator':op,'value':e.value,'unit':e.unit,'evidence':sentence.group(),'start':start,'end':end,'entity':asdict(e)}
                    break
            if found: break
        if found: rules.append(found)
        else: review.append({'evidence':sentence.group(),'reason':'Unsupported or ambiguous semantic context'})
    return {'candidates':rules,'review':review,'entities':[asdict(e) for e in entities]}


def verify(text):
    result = compile_rules(text)
    rules = result['candidates']
    for r in rules:
        if text[r['start']:r['end']] != r['evidence']:
            result['review'].append({'reason':'Evidence mismatch','evidence':r['evidence']})
    for field in FIELDS:
        group = [r for r in rules if r['field']==field]
        if not group: continue
        if len({r['unit'] for r in group}) > 1:
            result['review'].append({'reason':f'Mixed units for {field}'})
            continue
        lower = [(Decimal(r['value']),r['operator']=='gt') for r in group if r['operator'] in ('gt','gte','eq')]
        upper = [(Decimal(r['value']),r['operator']=='lt') for r in group if r['operator'] in ('lt','lte','eq')]
        if lower and upper:
            lo,ls = max(lower); hi,hs = min(upper,key=lambda p:(p[0],not p[1]))
            if lo>hi or (lo==hi and (ls or hs)):
                result['review'].append({'reason':f'Contradictory bounds for {field}'})
    result['status'] = 'manual_review' if result['review'] or not rules else 'candidate_verified'
    result['publication_authorized'] = False
    return result
