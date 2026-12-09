"""Rewrites long contextual-positioning lookups into faster ones with the same result.

HarfBuzz tries a lookup's subtables one after another on every glyph their coverage holds.  The
lookups below have hundreds of chain rules (format 3) on every letter, and each rule fails only
after looking at a neighbouring glyph; on text without marks all of them fail, one by one.

split_lookup (rules of one input glyph): the rules are grouped by the glyphs they accept at one
position (say the glyph before the letter).  Those glyphs are split into parts that every rule
takes whole or not at all, and each part gets a gate rule that calls, as a nested lookup, only
the rules that accept it, in their original order.  The parts do not overlap, so at most one gate
matches, and it runs the same first matching rule as before.  A gate for the whole lookup comes
first, so text with no mark there is rejected by one rule.  The gates have the lookup's own flags,
so they skip the same marks.  Only for one input glyph: a gate that matches when none of its rules
do would still move past its whole input, where the old lookup moved on by one glyph.

to_classes (rules of any length): the same rules as one class-based subtable (format 2), where
HarfBuzz goes straight to the rules for the current glyph's class.  Every rule becomes the rules
for the class sequences it covers, in the same order.
"""
import itertools

from fontTools.ttLib.tables import otTables as ot
from fontTools.otlLib import builder as otl

LEAF = 12   # a group this small is left as it is


def _subtables(lk):
    ext = lk.LookupType == 9
    sts = [s.ExtSubTable if ext else s for s in lk.SubTable]
    assert all(s.LookupType == 8 and s.Format == 3 for s in sts)
    return ext, sts


def _wrap(subs, ext):
    if not ext:
        return list(subs)
    out = []
    for s in subs:
        e = ot.ExtensionPos()
        e.Format = 1
        e.ExtensionLookupType = 8
        e.ExtSubTable = s
        out.append(e)
    return out


def _cov(st, key):
    kind, i = key
    lst = {'bt': st.BacktrackCoverage, 'in': st.InputCoverage, 'la': st.LookAheadCoverage}[kind]
    return lst[i].glyphs if i < len(lst) else None


def _union(sts, attr, n, gm):
    out = []
    for i in range(n):
        g = set()
        for st in sts:
            g.update(getattr(st, attr)[i].glyphs)
        out.append(sorted(g, key=lambda x: gm[x]))
    return out


def split_lookup(lookups, li, keys, gm, leaf=LEAF):
    """Rewrites lookups[li] in place; the nested lookups are appended.  keys: positions to split
    on, in order, as ('bt' | 'la', index)."""
    lk = lookups[li]
    ext, sts = _subtables(lk)
    assert all(len(s.InputCoverage) == 1 for s in sts)
    flags, mfs = lk.LookupFlag, getattr(lk, 'MarkFilteringSet', None)

    def new_lookup(subs):
        nl = otl.buildLookup(subs, flags=flags, markFilterSet=mfs)
        if ext:
            nl.SubTable = _wrap(nl.SubTable, True)
            nl.LookupType = 9
        lookups.append(nl)
        return len(lookups) - 1

    def gate(group, key, part, target):
        """A rule that every rule of the group needs to match, with `part` at `key`."""
        nbt = min(len(s.BacktrackCoverage) for s in group)
        nla = min(len(s.LookAheadCoverage) for s in group)
        bt = _union(group, 'BacktrackCoverage', nbt, gm)
        la = _union(group, 'LookAheadCoverage', nla, gm)
        if key is not None:
            {'bt': bt, 'la': la}[key[0]][key[1]] = part
        st = ot.ChainContextPos()
        st.Format = 3
        st.BacktrackCoverage = [otl.buildCoverage(x, gm) for x in bt]
        st.BacktrackGlyphCount = len(bt)
        st.InputCoverage = [otl.buildCoverage(x, gm) for x in _union(group, 'InputCoverage', 1, gm)]
        st.InputGlyphCount = 1
        st.LookAheadCoverage = [otl.buildCoverage(x, gm) for x in la]
        st.LookAheadGlyphCount = len(la)
        r = ot.PosLookupRecord()
        r.SequenceIndex = 0
        r.LookupListIndex = target
        st.PosLookupRecord = [r]
        st.PosCount = 1
        return st

    def make(group, keys):
        """Subtables of a lookup that does what `group` does."""
        if len(group) <= leaf or not keys:
            return group
        key, rest = keys[0], keys[1:]
        sets = [_cov(s, key) for s in group]
        if any(x is None for x in sets):
            return make(group, rest)
        sig = {}
        for j, gs in enumerate(sets):
            for g in gs:
                sig.setdefault(g, []).append(j)
        parts = {}
        for g, js in sig.items():
            parts.setdefault(tuple(js), []).append(g)
        if len(parts) == 1:
            return make(group, rest)
        subs = []
        for js, glyphs in sorted(parts.items(), key=lambda kv: min(gm[g] for g in kv[1])):
            sub = [group[j] for j in js]
            target = new_lookup(make(sub, rest))
            subs.append(gate(sub, key, sorted(glyphs, key=lambda x: gm[x]), target))
        return subs

    subs = make(sts, list(keys))
    if subs is sts:
        return
    top = [gate(sts, None, None, new_lookup(subs))] if len(subs) > 1 else subs
    lk.SubTable = _wrap(top, ext)
    lk.SubTableCount = len(top)


def _classdef(cls):
    cd = ot.ClassDef()
    cd.classDefs = dict(cls)
    return cd


def to_classes(lookups, li, gm, max_rules=2000):
    """Rewrites lookups[li] in place as one format 2 subtable, unless that takes more than
    max_rules rules (one subtable has to fit in 64K).  Returns the number of rules, or None."""
    lk = lookups[li]
    ext, sts = _subtables(lk)

    def classes(attr):
        """Glyphs split into classes that every coverage of this kind takes whole or not at all."""
        sig = {}
        for j, st in enumerate(sts):
            for i, cv in enumerate(getattr(st, attr)):
                for g in cv.glyphs:
                    sig.setdefault(g, []).append((j, i))
        parts = {}
        for g, k in sig.items():
            parts.setdefault(tuple(k), []).append(g)
        order = sorted(parts.values(), key=lambda gs: min(gm[g] for g in gs))
        cls = {g: n + 1 for n, gs in enumerate(order) for g in gs}
        return cls, len(order)

    cdefs = {}
    for attr in ('BacktrackCoverage', 'InputCoverage', 'LookAheadCoverage'):
        cdefs[attr] = classes(attr)

    def seq(st, attr):
        cls = cdefs[attr][0]
        return [sorted({cls[g] for g in cv.glyphs}) for cv in getattr(st, attr)]

    n = 0
    for st in sts:
        k = 1
        for x in seq(st, 'BacktrackCoverage') + seq(st, 'InputCoverage') + seq(st, 'LookAheadCoverage'):
            k *= len(x)
        n += k
    if n > max_rules:
        return None
    first = set()
    rulesets = {}
    for st in sts:
        first.update(st.InputCoverage[0].glyphs)
        bt, inp, la = seq(st, 'BacktrackCoverage'), seq(st, 'InputCoverage'), seq(st, 'LookAheadCoverage')
        for combo in itertools.product(*(bt + inp + la)):
            b, i, a = combo[:len(bt)], combo[len(bt):len(bt) + len(inp)], combo[len(bt) + len(inp):]
            r = ot.ChainPosClassRule()
            r.BacktrackGlyphCount = len(b)
            r.Backtrack = list(b)
            r.InputGlyphCount = len(i)
            r.Input = list(i[1:])
            r.LookAheadGlyphCount = len(a)
            r.LookAhead = list(a)
            r.PosLookupRecord = list(st.PosLookupRecord)
            r.PosCount = len(r.PosLookupRecord)
            rulesets.setdefault(i[0], []).append(r)
    st2 = ot.ChainContextPos()
    st2.Format = 2
    st2.Coverage = otl.buildCoverage(sorted(first, key=lambda x: gm[x]), gm)
    st2.BacktrackClassDef = _classdef(cdefs['BacktrackCoverage'][0])
    st2.InputClassDef = _classdef(cdefs['InputCoverage'][0])
    st2.LookAheadClassDef = _classdef(cdefs['LookAheadCoverage'][0])
    sets = []
    for c in range(cdefs['InputCoverage'][1] + 1):
        if c in rulesets:
            rs = ot.ChainPosClassSet()
            rs.ChainPosClassRule = rulesets[c]
            rs.ChainPosClassRuleCount = len(rulesets[c])
            sets.append(rs)
        else:
            sets.append(None)
    st2.ChainPosClassSet = sets
    st2.ChainPosClassSetCount = len(sets)
    lk.SubTable = _wrap([st2], ext)
    lk.SubTableCount = 1
    return sum(len(r) for r in rulesets.values())
