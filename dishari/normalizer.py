"""Conservative extraction: source offsets are Python character offsets."""
import re
from decimal import Decimal
from dataclasses import dataclass

NUMBER = r'(?<![\w.,+\-−])(?:[+\-−]\s*)?\d[\d,]*(?:\.\d+)?(?![\d,.]\d|[\w,])'
# The terminal boundary is applied after the unit, not between a number and %.
N = r'(?:[+\-−]\s*)?\d[\d,]*(?:\.\d+)?'
MAG = r'lakhs?|crores?|cr'
PATTERNS = {
    'money': re.compile(rf'(?<!\w)(?P<currency>INR|Rs\.?|₹|\$)\s*(?P<num>{N})(?:\s*(?P<scale>{MAG})\b)?(?![\w,]|\.\d)|(?<![\w.,+\-−])(?P<num2>{N})\s*(?P<scale2>{MAG})\b', re.I),
    'percentage': re.compile(rf'(?<![\w.,+\-−])(?P<num>{N})\s*(?:%|percent\b|per\s+cent\b)', re.I),
    'land': re.compile(rf'(?<![\w.,+\-−])(?P<num>{N})\s*(?P<unit>hectares?|ha|acres?|bighas?|sq\.?\s*(?:m|ft))\b', re.I),
}
VALID_NUMBER = re.compile(r'[+-]?(?:\d+|\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})+,\d{3})(?:\.\d+)?\Z')

@dataclass(frozen=True)
class Entity:
    kind: str
    raw: str
    start: int
    end: int
    value: str | None
    unit: str
    error: str | None = None


def parse_number(raw):
    raw = re.sub(r'\s+', '', raw).replace('−', '-')
    if not VALID_NUMBER.fullmatch(raw):
        raise ValueError('Malformed number or comma grouping')
    if len(raw) > 80:
        raise ValueError('Number too long')
    return Decimal(raw.replace(',', ''))


def normalize(text):
    entities = []
    for kind, pattern in PATTERNS.items():
        for m in pattern.finditer(text):
            g = m.groupdict()
            raw = m.group()
            unit = {'money': 'INR', 'percentage': '%', 'land': ''}[kind]
            if kind == 'money' and g.get('currency') == '$':
                unit = 'USD'
            elif kind == 'money' and not g.get('currency'):
                unit = 'unspecified_currency'
            elif kind == 'land':
                u = re.sub(r'[.\s]', '', g['unit'].lower())
                unit = {'ha':'hectare','hectares':'hectare','acres':'acre','bighas':'bigha','sqm':'m2','sqft':'ft2'}.get(u,u)
            try:
                value = parse_number(g.get('num') or g.get('num2'))
                scale = (g.get('scale') or g.get('scale2') or '').lower()
                if scale:
                    value *= 100000 if scale.startswith('lakh') else 10000000
                if value < 0:
                    raise ValueError('Negative value requires review')
                if kind == 'percentage' and value > 100:
                    raise ValueError('Percentage above 100 requires review')
                entities.append(Entity(kind,raw,m.start(),m.end(),format(value,'f'),unit))
            except ValueError as exc:
                entities.append(Entity(kind,raw,m.start(),m.end(),None,unit,str(exc)))
    return sorted(entities,key=lambda e:(e.start,e.end))
