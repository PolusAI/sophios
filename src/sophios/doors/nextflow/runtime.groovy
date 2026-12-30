def _nf_sh(val) {
    return "'" + val.toString().replace("'", "'\"'\"'") + "'"
}

def _nf_cmp_cid(List a, List b) {
    def lim = Math.min(a.size(), b.size())
    def diff = (0..<lim).findResult { idx ->
        def c = Long.compare(a[idx].longValue(), b[idx].longValue())
        c != 0 ? c : null
    }
    return diff != null ? diff : Integer.compare(a.size(), b.size())
}

def _nf_float_str(val) {
    def d = val.doubleValue()
    if( !Double.isFinite(d) )
        throw new IllegalStateException('NON_FINITE_FLOAT')
    def exact = new BigDecimal(d)
    if( exact.signum() == 0 )
        return Math.copySign(1.0d, d) < 0 ? '-0.0' : '0.0'
    def shortest = (1..17).findResult { precision ->
        [java.math.RoundingMode.FLOOR, java.math.RoundingMode.CEILING]
            .collect { mode -> exact.round(new java.math.MathContext(precision, mode)) }
            .findAll { digits -> Double.valueOf(digits.toString()).equals(d) }
            .sort { a, b -> (a - exact).abs() <=> (b - exact).abs() ?:
                a.unscaledValue().testBit(0) <=> b.unscaledValue().testBit(0) }[0]
    }.stripTrailingZeros()
    def point = shortest.precision() - shortest.scale()
    if( point > -4 && point <= 16 ) {
        def plain = shortest.toPlainString()
        return plain.contains('.') ? plain : plain + '.0'
    }
    def digits = shortest.unscaledValue().abs().toString()
    def exponent = point - 1
    return (shortest.signum() < 0 ? '-' : '') + digits[0] + (digits.length() > 1 ? '.' + digits.substring(1) : '') +
        'e' + (exponent < 0 ? '-' : '+') + (Math.abs(exponent) < 10 ? '0' : '') + Math.abs(exponent)
}

def _nf_check_long(val) {
    if( val instanceof Boolean )
        throw new IllegalArgumentException('INT_OVERFLOW')
    def bi = null
    if( val instanceof Integer || val instanceof Long || val instanceof BigInteger )
        bi = val.toBigInteger()
    else if( val instanceof String && val ==~ /[+-]?[0-9]+/ )
        bi = new BigInteger(val)
    else
        throw new IllegalArgumentException('Expected Int, got ' + val.inspect())
    def lim = BigInteger.valueOf(9223372036854775807L)
    if( bi.compareTo(lim.negate()) < 0 || bi.compareTo(lim) > 0 )
        throw new IllegalArgumentException('INT_OVERFLOW')
    return bi.longValue()
}

def _nf_param_camel(String k) {
    return k.replaceAll(/-([a-zA-Z0-9])/) { _m, ch -> ch.toUpperCase() }
}

def _nf_has_param(Map p, String k) {
    return p.containsKey(k) || (k.contains('-') && p.containsKey(_nf_param_camel(k)))
}

def _nf_get_param(Map p, String k) {
    return p.containsKey(k) ? p[k] : p[_nf_param_camel(k)]
}

def _nf_require_path(p) {
    if( p instanceof Map && (p.__tag__ == 'File' || p.__tag__ == 'Dir') )
        p = p.__val__
    def raw = (p instanceof Map && (p.__kind__ == 'File' || p.__kind__ == 'Directory')) ? p.path.toString() : p
    def fp = (raw instanceof java.nio.file.Path) ? raw : nextflow.Nextflow.file([glob: false], raw.toString())
    if( !fp.exists() )
        throw new IllegalArgumentException('MissingInputPath: Path does not exist: ' + p)
    return fp
}

def _nf_file_obj(p, bn, fmt, enc, comps) {
    return ['__kind__': 'File', 'path': p, 'basename': bn, 'fmt': fmt, 'enc': enc, 'companions': comps]
}

def _nf_decode(val, Map spec, Map abi, boolean strict = false) {
    def k = spec.k
    def opaque = abi != null
    if( opaque && abi.k == 'tuple' && k == 'Record' ) {
        def seq = (val instanceof List) ? val : [val]
        def fields = [:]
        (0..<abi.items.size()).each { idx ->
            def itAbi = abi.items[idx]
            def fn = itAbi.name.toString()
            fields[fn] = _nf_decode(seq[idx], spec.fields[fn], itAbi, strict)
        }
        return fields
    }
    if( k == 'Bool' ) {
        if( val instanceof Boolean )
            return val
        if( !strict && (val == 'true' || val == 'false') )
            return val == 'true'
        throw new IllegalArgumentException('Expected Bool, got ' + val.inspect())
    }
    if( k == 'Int' ) {
        if( strict ) {
            if( val instanceof Boolean || !(val instanceof Number) )
                throw new IllegalArgumentException('Expected Int, got ' + val.inspect())
            if( val instanceof Float || val instanceof Double || val instanceof BigDecimal ) {
                def bd = new BigDecimal(val.toString())
                if( bd.stripTrailingZeros().scale() > 0 )
                    throw new IllegalArgumentException('Expected Int, got ' + val.inspect())
                return bd.longValueExact()
            }
        }
        return _nf_check_long(val)
    }
    if( k == 'Float' ) {
        if( val instanceof Boolean || (strict && !(val instanceof Number)) )
            throw new IllegalArgumentException('Expected Float, got ' + val.inspect())
        def d = (val instanceof String) ? Double.parseDouble(val) : val.doubleValue()
        if( !Double.isFinite(d) )
            throw new IllegalArgumentException('NON_FINITE_FLOAT')
        return Double.valueOf(d)
    }
    if( k == 'String' ) {
        if( strict && !(val instanceof String) )
            throw new IllegalArgumentException('Expected String, got ' + val.inspect())
        return val.toString()
    }
    if( k == 'File' || k == 'Dir' ) {
        if( opaque ) {
            def single = (val instanceof List && val.size() == 1) ? val[0] : val
            if( single instanceof List )
                throw new IllegalStateException('CaptureFailed: expected single path, got ' + single.size())
            def fp = java.nio.file.Paths.get(single.toString())
            if( k == 'File' && !java.nio.file.Files.isRegularFile(fp) )
                throw new IllegalStateException('CaptureFailed: expected File at ' + fp)
            if( k == 'Dir' && !java.nio.file.Files.isDirectory(fp) )
                throw new IllegalStateException('CaptureFailed: expected Directory at ' + fp)
            if( k == 'File' && spec.comps ) {
                def bn = fp.getFileName().toString()
                def compPairs = spec.comps.collect { sfx ->
                    def cp = fp.getParent().resolve(bn + sfx)
                    if( !java.nio.file.Files.isRegularFile(cp) )
                        throw new IllegalStateException('CaptureFailed: missing companion ' + cp)
                    [sfx, cp]
                }
                return _nf_wrap_comp(fp, compPairs, spec.fmts ? spec.fmts[0] : null, spec.enc)
            }
            return nextflow.Nextflow.file([glob: false], single.toString())
        }
        if( k == 'Dir' ) {
            def p = (val instanceof Map) ? (val.path ?: val.location ?: val.basename).toString() : val.toString()
            return nextflow.Nextflow.file([glob: false], p)
        }
        def p = (val instanceof Map) ? (val.path ?: val.location).toString() : val.toString()
        def hasComps = (spec.comps && !spec.comps.isEmpty()) ||
            (val instanceof Map && val.companions instanceof List && !val.companions.isEmpty())
        if( !hasComps )
            return nextflow.Nextflow.file([glob: false], p)
        def bn = (val instanceof Map && val.basename) ? val.basename.toString() : p.tokenize('/').last()
        def comps = (val instanceof Map && val.companions instanceof List) ? val.companions.collect { pair ->
            def cp = (pair[1] instanceof Map) ? (pair[1].path ?: pair[1].location).toString() : pair[1].toString()
            def cbn = (pair[1] instanceof Map && pair[1].basename) ? pair[1].basename.toString() : cp.tokenize('/').last()
            [pair[0].toString(), _nf_file_obj(cp, cbn, null, null, [])]
        } : []
        def defaultFmt = spec.fmts ? spec.fmts[0] : null
        return _nf_file_obj(
            p, bn,
            (val instanceof Map && val.format) ? val.format : defaultFmt,
            (val instanceof Map && val.encoding) ? val.encoding : spec.enc,
            comps
        )
    }
    if( k == 'List' ) {
        if( strict && !(val instanceof List) )
            throw new IllegalArgumentException('Expected List, got ' + val.inspect())
        def xs = opaque ? ((val instanceof List) ? val : (val == null ? [] : [val])) : val
        def elemAbi = opaque ? ['k': abi.k == 'tuple' ? 'val' : abi.k] : null
        return xs.collect { item -> _nf_decode(item, spec.elem, elemAbi, strict) }
    }
    if( k == 'Map' ) {
        if( strict && !(val instanceof Map) )
            throw new IllegalArgumentException('Expected Map, got ' + val.inspect())
        def raw = (!strict && val instanceof Map && val.__kind__ == 'Map') ? val.entries : val
        def subAbi = opaque ? ['k': 'val'] : null
        return raw.keySet().sort().collectEntries { mk -> [mk.toString(), _nf_decode(raw[mk], spec.val, subAbi, strict)] }
    }
    if( k == 'Record' ) {
        if( strict ) {
            if( spec.fields.isEmpty() ) {
                if( val == null || (val instanceof Map && val.isEmpty()) )
                    return [:]
                throw new IllegalArgumentException('Expected Unit, got ' + val.inspect())
            }
            if( !(val instanceof Map) || val.keySet() != spec.fields.keySet() )
                throw new IllegalArgumentException('Expected Record ' + spec.fields.keySet() + ', got ' + val.inspect())
        }
        def subAbi = opaque ? ['k': 'val'] : null
        return spec.fields.keySet().sort().collectEntries { fn -> [fn, _nf_decode(val[fn], spec.fields[fn], subAbi, strict)] }
    }
    if( k == 'Sum' ) {
        def arms = spec.arms
        if( !strict && val instanceof Map && val.containsKey('__tag__') && arms.containsKey(val.__tag__.toString()) ) {
            def lbl = val.__tag__.toString()
            return ['__tag__': lbl, '__val__': _nf_decode(val.__val__, arms[lbl], abi, strict)]
        }
        if( arms.keySet() == (['Null', 'Some'] as Set) ) {
            def isEmptyPath = opaque && abi.k == 'path' && val instanceof List && val.isEmpty()
            if( val == null || isEmptyPath )
                return ['__tag__': 'Null', '__val__': [:]]
            return ['__tag__': 'Some', '__val__': _nf_decode(val, arms['Some'], abi, strict)]
        }
        if( strict ) {
            if( arms.values().every { a -> a.k == 'Record' && a.fields.isEmpty() } ) {
                if( val instanceof String && arms.containsKey(val) )
                    return ['__tag__': val, '__val__': [:]]
                throw new IllegalArgumentException('Expected Enum, got ' + val.inspect())
            }
            if( val instanceof Map && val.size() == 1 ) {
                def entry = val.entrySet().iterator().next()
                def lbl = entry.key.toString()
                if( arms.containsKey(lbl) )
                    return ['__tag__': lbl, '__val__': _nf_decode(entry.value, arms[lbl], abi, true)]
            }
            throw new IllegalArgumentException('Expected Sum, got ' + val.inspect())
        }
        if( opaque ) {
            def tag = null
            if( val instanceof Boolean && arms.containsKey('Bool') ) tag = 'Bool'
            else if( (val instanceof Integer || val instanceof Long || val instanceof BigInteger) && arms.containsKey('Int') ) tag = 'Int'
            else if( (val instanceof Float || val instanceof Double || val instanceof BigDecimal) && arms.containsKey('Float') ) tag = 'Float'
            else if( val instanceof java.nio.file.Path ) {
                def want = java.nio.file.Files.isDirectory(val) ? 'Dir' : 'File'
                if( arms.containsKey(want) ) tag = want
            } else if( val instanceof List && arms.containsKey('List') ) tag = 'List'
            else if( val instanceof Map && arms.containsKey('Map') ) tag = 'Map'
            else if( val instanceof String && arms.containsKey(val) && arms[val].k == 'Record' && arms[val].fields.isEmpty() )
                return ['__tag__': val, '__val__': [:]]
            else if( arms.containsKey('String') ) tag = 'String'
            if( tag != null )
                return ['__tag__': tag, '__val__': _nf_decode(val, arms[tag], abi)]
        }
        if( val instanceof String && arms.containsKey(val) )
            return ['__tag__': val, '__val__': [:]]
        throw new IllegalArgumentException('Invalid Sum input: ' + val.inspect())
    }
    if( k == 'Any' ) {
        if( !strict && val instanceof Map && val.__kind__ == 'Dyn' )
            return opaque ? val : ['__kind__': 'Dyn', 'spec': val.spec, '__val__': _nf_decode(val.__val__, val.spec, null)]
        if( opaque || strict ) {
            def dp = _nf_dyn_from_groovy(val)
            return ['__kind__': 'Dyn', 'spec': dp[0], '__val__': dp[1]]
        }
        throw new IllegalArgumentException('Expected Dyn wrapper for Any input')
    }
    return val
}

def _nf_in(val, Map spec) {
    return _nf_decode(val, spec, null)
}

def _nf_subformats(vf, tfmts) {
    return !tfmts || (vf != null && tfmts.any { gf -> vf == gf || vf.startsWith(gf + '/') })
}

def _nf_has_type(val, valSpec, Map spec) {
    def k = spec.k
    if( k == 'Any' )
        return val instanceof Map && val.__kind__ == 'Dyn'
    if( k == 'Bool' )
        return val instanceof Boolean
    if( k == 'Int' )
        return val instanceof Long
    if( k == 'Float' )
        return val instanceof Double && Double.isFinite(val.doubleValue())
    if( k == 'String' )
        return val instanceof String
    if( k == 'File' ) {
        def isMap = val instanceof Map && val.__kind__ == 'File'
        if( !isMap && !(val instanceof java.nio.file.Path && (valSpec == null || valSpec.k == 'File')) )
            return false
        def vf = isMap ? val.fmt : (valSpec?.fmts ? valSpec.fmts[0] : null)
        def ve = isMap ? val.enc : valSpec?.enc
        if( !_nf_subformats(vf, spec.fmts ?: []) || (spec.enc != null && ve != spec.enc) )
            return false
        def have = isMap ? (val.companions.collect { pair -> pair[0] } as Set) : ([] as Set)
        return spec.comps.every { req -> have.contains(req) }
    }
    if( k == 'Dir' ) {
        if( !(val instanceof java.nio.file.Path && valSpec?.k == 'Dir') )
            return false
        return _nf_subformats(valSpec?.fmt, spec.fmt ? [spec.fmt] : [])
    }
    if( k == 'List' )
        return val instanceof List && !(val instanceof Map) && val.every { item -> _nf_has_type(item, valSpec?.elem, spec.elem) }
    if( k == 'Map' )
        return val instanceof Map && (valSpec == null || valSpec.k == 'Map') && !val.containsKey('__tag__') && !val.containsKey('__kind__') &&
            val.values().every { item -> _nf_has_type(item, valSpec?.val, spec.val) }
    if( k == 'Record' ) {
        if( !(val instanceof Map && (valSpec == null || valSpec.k == 'Record') && !val.containsKey('__tag__') && !val.containsKey('__kind__')) )
            return false
        return val.keySet() == spec.fields.keySet() && spec.fields.every { fn, fs -> _nf_has_type(val[fn], valSpec?.fields?.get(fn), fs) }
    }
    if( k == 'Sum' ) {
        if( !(val instanceof Map && val.containsKey('__tag__')) )
            return false
        return spec.arms.containsKey(val.__tag__) && _nf_has_type(val.__val__, valSpec?.arms?.get(val.__tag__), spec.arms[val.__tag__])
    }
    return false
}

def _nf_unbox(val, Map spec) {
    if( !(val instanceof Map && val.__kind__ == 'Dyn') || !_nf_has_type(val.__val__, val.spec, spec) )
        throw new IllegalStateException('TYPE_MISMATCH')
    return val.__val__
}

def _nf_utf8_cmp(String a, String b) {
    return java.util.Arrays.compareUnsigned(
        a.getBytes(java.nio.charset.StandardCharsets.UTF_8),
        b.getBytes(java.nio.charset.StandardCharsets.UTF_8)
    )
}

def _nf_sort_paths(v) {
    def xs = (v instanceof List) ? v : [v]
    return xs.sort(false) { a, b -> _nf_utf8_cmp(a.toString(), b.toString()) }
}

def _nf_stage_file(p) {
    if( p instanceof Map && p.__kind__ == 'File' && p.companions )
        return [_nf_require_path(p.path)] + p.companions.collect { pair -> _nf_require_path(pair[1].path) }
    return _nf_require_path(p)
}

def _nf_wrap_comp(p, List compPairs, fmt, enc) {
    def comps = compPairs.collect { pair ->
        def cs = pair[1].toString()
        [pair[0], _nf_file_obj(cs, cs.tokenize('/').last(), null, null, [])]
    }
    return _nf_file_obj(p.toString(), p.toString().tokenize('/').last(), fmt, enc, comps)
}

def _nf_canon_double(val) {
    double d = val.doubleValue()
    return Double.doubleToRawLongBits(d) == Long.MIN_VALUE ? 0.0d : d
}

def _nf_cmp(String op, lv, rv) {
    if( (lv instanceof Double && rv instanceof Double) || (lv instanceof Long && rv instanceof Long) ) {
        int c = (lv instanceof Double) ?
            Double.compare(_nf_canon_double(lv), _nf_canon_double(rv)) :
            Long.compare(lv.longValue(), rv.longValue())
        return op == '==' ? c == 0 : op == '!=' ? c != 0 : op == '<' ? c < 0 :
            op == '<=' ? c <= 0 : op == '>' ? c > 0 : c >= 0
    }
    return op == '==' ? (lv == rv) : (lv != rv)
}

def _nf_index(target, idx) {
    if( target instanceof List ) {
        def i = idx.longValue()
        if( i < 0L || i >= target.size() )
            throw new IllegalStateException('INDEX_OUT_OF_BOUNDS')
        return target[i.intValue()]
    }
    def k = idx.toString()
    if( !target.containsKey(k) )
        throw new IllegalStateException('KEY_NOT_FOUND')
    return target[k]
}

def _nf_zip(List seqs) {
    def n = seqs[0].size()
    if( seqs.drop(1).any { s -> s.size() != n } )
        throw new IllegalStateException('LENGTH_MISMATCH')
    return (0..<n).collect { r -> (0..<seqs.size()).collectEntries { c -> ['_' + c, seqs[c][r]] } }
}

def _nf_product(List seqs) {
    def combos = [[]]
    seqs.each { seq -> combos = combos.collectMany { prefix -> seq.collect { item -> prefix + [item] } } }
    return combos.collect { combo -> (0..<combo.size()).collectEntries { c -> ['_' + c, combo[c]] } }
}

def _nf_group_by(List recs, String keyField) {
    return recs.groupBy { r -> r[keyField] }.collect { kv, bucket -> ['items': bucket, 'key': kv] }
}

def _nf_join_recs(List lefts, List rights, String lk, String rk) {
    def rIndex = rights.groupBy { r -> r[rk] }
    return lefts.collectMany { l ->
        def kv = l[lk]
        (rIndex[kv] ?: []).collect { r -> ['key': kv, 'left': l, 'right': r] }
    }
}

def _nf_copy_one(src, dst, boolean replaceExisting) {
    if( src.equals(dst) )
        return dst
    java.nio.file.Files.createDirectories(dst.getParent())
    if( replaceExisting ) {
        if( java.nio.file.Files.isDirectory(dst, java.nio.file.LinkOption.NOFOLLOW_LINKS) )
            dst.deleteDir()
        else
            java.nio.file.Files.deleteIfExists(dst)
    }
    nextflow.Nextflow.file([glob: false], src.toString()).copyTo(dst)
    return dst
}

def _nf_alloc_target_dir(List groupNames, outDir, Set taken) {
    if( groupNames.every { gn -> !taken.contains(gn) } ) {
        taken.addAll(groupNames)
        return outDir
    }
    def slot = (2..(taken.size() + 2)).collect { n -> '_item_' + n }
        .find { cand -> !taken.contains(cand) }
    taken.add(slot)
    return outDir.resolve(slot)
}

def _nf_find_published(src, Map copies) {
    def realParent = copies.keySet().find { held -> src.startsWith(held) && !src.equals(held) }
    if( realParent != null )
        return copies[realParent].resolve(realParent.relativize(src))
    return copies[src]
}

def _nf_publish_path(src, String base, List groupNames, outDir, Map copies, Set taken, boolean replaceExisting) {
    def existing = _nf_find_published(src, copies)
    if( existing != null )
        return existing
    def dst = _nf_copy_one(src, _nf_alloc_target_dir(groupNames, outDir, taken).resolve(base), replaceExisting)
    copies[src] = dst
    return dst
}

def _nf_publish_file_group(Map val, outDir, Map copies, Set taken, boolean replaceExisting) {
    def src = java.nio.file.Paths.get(val.path.toString()).toAbsolutePath().normalize()
    def base = val.basename.toString()
    def groupNames = [base] + val.companions.collect { pair -> pair[1].basename.toString() }
    def dst = _nf_publish_path(src, base, groupNames, outDir, copies, taken, replaceExisting)
    def comps = val.companions.collect { pair ->
        def cf = pair[1]
        def cSrc = java.nio.file.Paths.get(cf.path.toString()).toAbsolutePath().normalize()
        def cDst = dst.getParent().resolve(cf.basename.toString())
        if( _nf_find_published(cSrc, copies) != cDst ) {
            taken.add(cf.basename.toString())
            _nf_copy_one(cSrc, cDst, replaceExisting)
            copies[cSrc] = cDst
        }
        [pair[0], ['class': 'File', 'path': cDst.toString(), 'basename': cf.basename]]
    }
    return [dst, comps]
}

def _nf_collect_dirs(val, Map spec, List acc) {
    def k = spec.k
    if( k == 'Dir' )
        acc.add(java.nio.file.Paths.get(val.toString()).toAbsolutePath().normalize())
    else if( k == 'List' )
        val.each { item -> _nf_collect_dirs(item, spec.elem, acc) }
    else if( k == 'Map' )
        val.values().each { v -> _nf_collect_dirs(v, spec.val, acc) }
    else if( k == 'Record' )
        spec.fields.each { fn, fs -> _nf_collect_dirs(val[fn], fs, acc) }
    else if( k == 'Sum' )
        _nf_collect_dirs(val.__val__, spec.arms[val.__tag__.toString()], acc)
    else if( k == 'Any' && val instanceof Map && val.__kind__ == 'Dyn' )
        _nf_collect_dirs(val.__val__, val.spec, acc)
}

def _nf_to_wire(val, Map spec, outDir, Map copies, Set taken, boolean service, boolean replaceExisting) {
    def k = spec.k
    if( k == 'Float' ) {
        def d = val.doubleValue()
        if( d == 0.0d && Math.copySign(1.0d, d) < 0 )
            return service ? 0.0d : '-0.0'
        return val
    }
    if( k == 'File' || k == 'Dir' ) {
        def isFile = k == 'File'
        def isMap = isFile && val instanceof Map && val.__kind__ == 'File'
        def dst
        def comps = []
        if( isMap ) {
            def pub = _nf_publish_file_group(val, outDir, copies, taken, replaceExisting)
            dst = pub[0]
            comps = pub[1]
        } else {
            def src = java.nio.file.Paths.get(val.toString()).toAbsolutePath().normalize()
            def bn = src.getFileName().toString()
            dst = _nf_publish_path(src, bn, [bn], outDir, copies, taken, replaceExisting)
        }
        def cls = isFile ? 'File' : 'Directory'
        if( service )
            return ['class': cls, 'path': dst.toString()]
        def res = ['class': cls, 'path': dst.toString(), 'basename': isMap ? val.basename : dst.getFileName().toString()]
        def outFmt = isMap ? val.fmt : (isFile ? (spec.fmts ? spec.fmts[0] : null) : spec.fmt)
        def outEnc = isMap ? val.enc : (isFile ? spec.enc : null)
        if( outFmt != null )
            res['format'] = outFmt
        if( outEnc != null )
            res['encoding'] = outEnc
        if( comps )
            res['companions'] = comps
        return res
    }
    if( k == 'List' )
        return val.collect { item -> _nf_to_wire(item, spec.elem, outDir, copies, taken, service, replaceExisting) }
    if( k == 'Map' )
        return ['__kind__': 'Map', 'entries': val.collectEntries { mk, mv -> [mk, _nf_to_wire(mv, spec.val, outDir, copies, taken, service, replaceExisting)] }]
    if( k == 'Record' )
        return spec.fields.collectEntries { fn, fs -> [fn, _nf_to_wire(val[fn], fs, outDir, copies, taken, service, replaceExisting)] }
    if( k == 'Sum' ) {
        def tag = val.__tag__.toString()
        if( service && tag == 'Null' )
            return null
        return [
            '__tag__': tag,
            '__val__': _nf_to_wire(val.__val__, spec.arms[tag], outDir, copies, taken, service, replaceExisting)
        ]
    }
    if( k == 'Any' ) {
        return [
            '__kind__': 'Dyn',
            'spec': val.spec,
            '__val__': _nf_to_wire(val.__val__, val.spec, outDir, copies, taken, service, replaceExisting)
        ]
    }
    return val
}

def _nf_wire_record(Map rec, Map recSpec, outDir, boolean service, boolean replaceExisting) {
    def copies = [:]
    def taken = [] as Set
    def allDirs = []
    _nf_collect_dirs(rec, recSpec, allDirs)
    allDirs.findAll { p -> !allDirs.any { h -> !p.equals(h) && p.startsWith(h) } }
        .each { p ->
            def bn = p.getFileName().toString()
            _nf_publish_path(p, bn, [bn], outDir, copies, taken, replaceExisting)
        }
    return _nf_to_wire(rec, recSpec, outDir, copies, taken, service, replaceExisting)
}

def _nf_to_opaque_item(val, Map abi) {
    if( val instanceof java.nio.file.Path )
        return nextflow.Nextflow.file([glob: false, checkIfExists: true], val.toString())
    if( val instanceof Map && val.containsKey('__tag__') ) {
        def tag = val.__tag__.toString()
        if( tag == 'Null' )
            return abi.k == 'path' ? [] : null
        def inner = val.__val__
        if( tag != 'Some' && inner instanceof Map && inner.isEmpty() )
            return tag
        return _nf_to_opaque_item(inner, abi)
    }
    if( val instanceof Map && val.__kind__ == 'Dyn' )
        return _nf_to_opaque_item(val.__val__, abi)
    if( val instanceof Map && val.__kind__ == 'File' )
        return nextflow.Nextflow.file([glob: false, checkIfExists: true], val.path.toString())
    if( val instanceof Map )
        return val.collectEntries { mk, mv -> [mk, _nf_to_opaque_item(mv, ['k': 'val'])] }
    if( val instanceof List )
        return val.collect { elem -> _nf_to_opaque_item(elem, abi) }
    return val
}

def _nf_to_opaque(Map portVals, Map chanAbi) {
    if( chanAbi.k == 'tuple' )
        return chanAbi.items.collect { item -> _nf_to_opaque_item(portVals[item.port], item) }
    return _nf_to_opaque_item(portVals[chanAbi.port], chanAbi)
}

def _nf_dyn_common_spec(List specs) {
    return (specs && specs.every { s -> s == specs[0] }) ? specs[0] : ['k': 'Any']
}

def _nf_dyn_from_groovy(raw) {
    if( raw instanceof Boolean )
        return [['k': 'Bool'], raw]
    if( raw instanceof Integer || raw instanceof Long || raw instanceof BigInteger )
        return [['k': 'Int'], _nf_check_long(raw)]
    if( raw instanceof Float || raw instanceof Double || raw instanceof BigDecimal )
        return [['k': 'Float'], Double.valueOf(raw.doubleValue())]
    if( raw instanceof java.nio.file.Path ) {
        def ts = java.nio.file.Files.isDirectory(raw) ?
            ['k': 'Dir', 'fmt': null, 'of': null] : ['k': 'File', 'fmts': [], 'enc': null, 'comps': []]
        return [ts, raw]
    }
    if( raw instanceof List ) {
        def pairs = raw.collect { item -> _nf_dyn_from_groovy(item) }
        def elemSpec = _nf_dyn_common_spec(pairs.collect { p -> p[0] })
        def vals = pairs.collect { p -> elemSpec.k == 'Any' ? ['__kind__': 'Dyn', 'spec': p[0], '__val__': p[1]] : p[1] }
        return [['k': 'List', 'elem': elemSpec], vals]
    }
    if( raw instanceof Map ) {
        def pairs = raw.keySet().sort().collectEntries { mk -> [mk.toString(), _nf_dyn_from_groovy(raw[mk])] }
        def valSpec = _nf_dyn_common_spec(pairs.values().collect { p -> p[0] })
        def entries = pairs.collectEntries { mk, p ->
            [mk, valSpec.k == 'Any' ? ['__kind__': 'Dyn', 'spec': p[0], '__val__': p[1]] : p[1]]
        }
        return [['k': 'Map', 'val': valSpec], entries]
    }
    return [['k': 'String'], raw == null ? '' : raw.toString()]
}

def _nf_pair_opaque_out(List cids, List outs, Map abi, Map tspec) {
    if( cids.isEmpty() )
        return []
    if( abi.optional ) {
        if( outs.isEmpty() )
            return [[cids[0], ['__tag__': 'Null', '__val__': [:]]]]
        return [[cids[0], ['__tag__': 'Some', '__val__': _nf_decode(outs[0], tspec.arms['Some'], abi)]]]
    }
    if( outs.size() != cids.size() )
        throw new IllegalStateException('CaptureFailed: opaque output count ' + outs.size() + ' != ' + cids.size())
    return (0..<cids.size()).collect { idx -> [cids[idx], _nf_decode(outs[idx], tspec, abi)] }
}

def _nf_text(p) {
    if( !java.nio.file.Files.isRegularFile(p) )
        throw new IllegalStateException('CaptureFailed: missing read file ' + p)
    def raw = java.nio.file.Files.readAllBytes(p)
    if( raw.length > 65536 )
        throw new IllegalStateException('CaptureFailed: read > 64KiB')
    try {
        return java.nio.charset.StandardCharsets.UTF_8.newDecoder()
            .decode(java.nio.ByteBuffer.wrap(raw)).toString()
    } catch( java.nio.charset.CharacterCodingException err ) {
        throw new IllegalStateException('CaptureFailed: invalid UTF-8')
    }
}

def _nf_read(p, Map spec) {
    def txt = _nf_text(p)
    try {
        def parsed = new groovy.json.JsonSlurper().parseText(txt.trim())
        return _nf_decode(parsed, spec, null, true)
    } catch( Exception err ) {
        if( err instanceof IllegalStateException && err.message?.startsWith('CaptureFailed:') )
            throw err
        throw new IllegalStateException('CaptureFailed: ' + err.message)
    }
}

def _nf_to_data_obj(val, Map spec) {
    def k = spec.k
    if( k == 'List' )
        return val.collect { item -> _nf_to_data_obj(item, spec.elem) }
    if( k == 'Map' )
        return val.collectEntries { mk, mv -> [mk, _nf_to_data_obj(mv, spec.val)] }
    if( k == 'Record' ) {
        if( spec.fields.isEmpty() )
            return null
        return spec.fields.collectEntries { fn, fs -> [fn, _nf_to_data_obj(val[fn], fs)] }
    }
    if( k == 'Sum' ) {
        def tag = val.__tag__.toString()
        if( spec.arms.size() == 2 && spec.arms.containsKey('Some') && spec.arms.containsKey('Null') )
            return tag == 'Null' ? null : _nf_to_data_obj(val.__val__, spec.arms['Some'])
        if( spec.arms.values().every { a -> a.k == 'Record' && a.fields.isEmpty() } )
            return tag
        return [(tag): _nf_to_data_obj(val.__val__, spec.arms[tag])]
    }
    if( k == 'Any' && val instanceof Map && val.__kind__ == 'Dyn' )
        return _nf_to_data_obj(val.__val__, val.spec)
    return val
}

def _nf_stage_data(val, Map spec) {
    if( spec.k == 'String' )
        return val.toString()
    return groovy.json.JsonOutput.toJson(_nf_to_data_obj(val, spec))
}
