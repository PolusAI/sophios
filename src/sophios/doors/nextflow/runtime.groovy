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
    def parts = k.split('-')
    def sb = new StringBuilder()
    parts.eachWithIndex { part, idx ->
        sb << (idx > 0 ? org.apache.commons.lang3.StringUtils.capitalize(part) : part)
    }
    return sb.toString()
}

def _nf_has_param(Map p, String k) {
    return p.containsKey(k) || (k.contains('-') && p.containsKey(_nf_param_camel(k)))
}

def _nf_get_param(Map p, String k) {
    return p.containsKey(k) ? p[k] : p[_nf_param_camel(k)]
}

def _nf_in(val, Map spec) {
    def k = spec.k
    if( k == 'Bool' ) {
        if( val instanceof Boolean )
            return val
        if( val == 'true' || val == 'false' )
            return val == 'true'
        throw new IllegalArgumentException('Expected Bool, got ' + val.inspect())
    }
    if( k == 'Int' )
        return _nf_check_long(val)
    if( k == 'Float' ) {
        if( val instanceof Boolean )
            throw new IllegalArgumentException('Expected Float, got ' + val.inspect())
        def d = (val instanceof String) ? Double.parseDouble(val) : val.doubleValue()
        if( !Double.isFinite(d) )
            throw new IllegalArgumentException('NON_FINITE_FLOAT')
        return Double.valueOf(d)
    }
    if( k == 'String' )
        return val.toString()
    if( k == 'File' ) {
        def p = (val instanceof Map) ? (val.path ?: val.location).toString() : val.toString()
        def bn = (val instanceof Map && val.basename) ? val.basename.toString() :
            p.tokenize('/').last()
        def comps = []
        if( val instanceof Map && val.companions instanceof List )
            comps = val.companions.collect { pair -> [pair[0].toString(), _nf_in(pair[1], ['k': 'File', 'fmts': [], 'enc': null, 'comps': []])] }
        else if( val instanceof Map && val.secondaryFiles instanceof List )
            comps = val.secondaryFiles.collect { sf ->
                def sfp = (sf instanceof Map) ? (sf.path ?: sf.location).toString() : sf.toString()
                def sfb = sfp.tokenize('/').last()
                def sfx = sfb.startsWith(bn) ? sfb.substring(bn.length()) : sfb
                [sfx, ['__kind__': 'File', 'path': sfp, 'basename': sfb, 'fmt': null, 'enc': null, 'companions': []]]
            }
        def defaultFmt = spec.fmts ? spec.fmts[0] : spec.fmt
        return [
            '__kind__': 'File',
            'path': p,
            'basename': bn,
            'fmt': (val instanceof Map && val.format) ? val.format : defaultFmt,
            'enc': (val instanceof Map && val.encoding) ? val.encoding : spec.enc,
            'companions': comps
        ]
    }
    if( k == 'Dir' ) {
        def p = (val instanceof Map) ? (val.path ?: val.location ?: val.basename).toString() : val.toString()
        def trimmed = p.endsWith('/') && p.length() > 1 ? p.substring(0, p.length() - 1) : p
        def bn = (val instanceof Map && val.basename) ? val.basename.toString() : trimmed.tokenize('/').last()
        return [
            '__kind__': 'Directory',
            'path': p,
            'basename': bn,
            'fmt': (val instanceof Map && val.format) ? val.format : spec.fmt
        ]
    }
    if( k == 'List' )
        return val.collect { item -> _nf_in(item, spec.elem) }
    if( k == 'Map' ) {
        def raw = (val instanceof Map && val.__kind__ == 'Map') ? val.entries : val
        def out = [:]
        raw.keySet().sort().each { mk -> out[mk.toString()] = _nf_in(raw[mk], spec.val) }
        return ['__kind__': 'Map', 'entries': out]
    }
    if( k == 'Record' ) {
        def fspecs = spec.fields
        if( fspecs.isEmpty() )
            return ['__kind__': 'Record', 'fields': [:]]
        def raw = (val instanceof Map && val.__kind__ == 'Record') ? val.fields : val
        def out = [:]
        fspecs.keySet().sort().each { fn -> out[fn] = _nf_in(raw[fn], fspecs[fn]) }
        return ['__kind__': 'Record', 'fields': out]
    }
    if( k == 'Sum' ) {
        def arms = spec.arms
        if( val instanceof Map && val.containsKey('__tag__') && arms.containsKey(val.__tag__.toString()) ) {
            def lbl = val.__tag__.toString()
            return ['__tag__': lbl, '__val__': _nf_in(val.__val__, arms[lbl])]
        }
        if( arms.keySet() == (['Null', 'Some'] as Set) ) {
            if( val == null )
                return ['__tag__': 'Null', '__val__': ['__kind__': 'Record', 'fields': [:]]]
            return ['__tag__': 'Some', '__val__': _nf_in(val, arms['Some'])]
        }
        if( val instanceof String && arms.containsKey(val) )
            return ['__tag__': val, '__val__': ['__kind__': 'Record', 'fields': [:]]]
        throw new IllegalArgumentException('Invalid Sum input: ' + val.inspect())
    }
    if( k == 'Any' ) {
        if( val instanceof Map && val.__kind__ == 'Dyn' )
            return ['__kind__': 'Dyn', 'spec': val.spec, '__val__': _nf_in(val.__val__, val.spec)]
        throw new IllegalArgumentException('Expected Dyn wrapper for Any input')
    }
    return val
}

def _nf_subformat_one(vf, gf) {
    return vf != null && (vf == gf || vf.startsWith(gf + '/'))
}

def _nf_subformat(vf, tf) {
    return tf == null || _nf_subformat_one(vf, tf)
}

def _nf_subformats(vf, tfmts) {
    if( !tfmts )
        return true
    return tfmts.any { gf -> _nf_subformat_one(vf, gf) }
}

def _nf_has_type(val, Map spec) {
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
        if( !(val instanceof Map && val.__kind__ == 'File') )
            return false
        def reqFmts = spec.fmts != null ? spec.fmts : (spec.fmt != null ? [spec.fmt] : [])
        if( !_nf_subformats(val.fmt, reqFmts) )
            return false
        if( spec.enc != null && val.enc != spec.enc )
            return false
        def have = val.companions.collect { pair -> pair[0] } as Set
        return spec.comps.every { req -> have.contains(req) }
    }
    if( k == 'Dir' )
        return val instanceof Map && val.__kind__ == 'Directory' && _nf_subformat(val.fmt, spec.fmt)
    if( k == 'List' )
        return val instanceof List && !(val instanceof Map) && val.every { item -> _nf_has_type(item, spec.elem) }
    if( k == 'Map' )
        return val instanceof Map && val.__kind__ == 'Map' &&
            val.entries.values().every { item -> _nf_has_type(item, spec.val) }
    if( k == 'Record' ) {
        if( !(val instanceof Map && val.__kind__ == 'Record') )
            return false
        def fspecs = spec.fields
        def fv = val.fields
        return fv.keySet() == fspecs.keySet() && fspecs.every { fn, fs -> _nf_has_type(fv[fn], fs) }
    }
    if( k == 'Sum' ) {
        if( !(val instanceof Map && val.containsKey('__tag__')) )
            return false
        def arms = spec.arms
        return arms.containsKey(val.__tag__) && _nf_has_type(val.__val__, arms[val.__tag__])
    }
    return false
}

def _nf_unbox(val, Map spec) {
    if( !(val instanceof Map && val.__kind__ == 'Dyn') )
        throw new IllegalStateException('TYPE_MISMATCH')
    def inner = val.__val__
    if( !_nf_has_type(inner, spec) )
        throw new IllegalStateException('TYPE_MISMATCH')
    return inner
}

def _nf_dehydrate_node(val, List files, boolean allowMissingDir) {
    if( val instanceof List )
        return val.collect { item -> _nf_dehydrate_node(item, files, allowMissingDir) }
    if( val instanceof Map ) {
        if( val.__kind__ == 'File' ) {
            def p = file(val.path.toString(), glob: false)
            if( !p.exists() )
                throw new IllegalArgumentException('MissingInputPath: File does not exist: ' + val.path)
            def idx = files.size()
            files.add(p)
            def comps = val.companions.collect { pair ->
                [pair[0], _nf_dehydrate_node(pair[1], files, false)]
            }
            return ['__kind__': 'FileRef', 'idx': idx, 'basename': val.basename, 'fmt': val.fmt, 'enc': val.enc, 'companions': comps]
        }
        if( val.__kind__ == 'Directory' ) {
            def p = file(val.path.toString(), glob: false)
            if( !p.exists() ) {
                if( !allowMissingDir )
                    throw new IllegalArgumentException('MissingInputPath: Directory does not exist: ' + val.path)
                return ['__kind__': 'DirRef', 'idx': -1, 'basename': val.basename, 'fmt': val.fmt]
            }
            def idx = files.size()
            files.add(p)
            return ['__kind__': 'DirRef', 'idx': idx, 'basename': val.basename, 'fmt': val.fmt]
        }
        def copy = [:]
        val.each { mk, mv -> copy[mk] = _nf_dehydrate_node(mv, files, allowMissingDir) }
        return copy
    }
    return val
}

def _nf_dehydrate(Map portMap, Set writablePorts) {
    def files = []
    def meta = [:]
    portMap.each { mk, mv ->
        meta[mk] = _nf_dehydrate_node(mv, files, writablePorts.contains(mk))
    }
    return [meta, files]
}

def _nf_rehydrate_node(meta, List flist) {
    if( meta instanceof List )
        return meta.collect { item -> _nf_rehydrate_node(item, flist) }
    if( meta instanceof Map ) {
        if( meta.__kind__ == 'FileRef' ) {
            def p = flist[meta.idx.intValue()].toString()
            def comps = meta.companions.collect { pair ->
                [pair[0], _nf_rehydrate_node(pair[1], flist)]
            }
            return ['__kind__': 'File', 'path': p, 'basename': meta.basename, 'fmt': meta.fmt, 'enc': meta.enc, 'companions': comps]
        }
        if( meta.__kind__ == 'DirRef' ) {
            def idx = meta.idx.intValue()
            if( idx < 0 )
                return ['__kind__': 'Directory', 'path': meta.basename.toString(), 'missing': true, 'basename': meta.basename, 'fmt': meta.fmt]
            def p = flist[idx].toString()
            return ['__kind__': 'Directory', 'path': p, 'basename': meta.basename, 'fmt': meta.fmt]
        }
        def copy = [:]
        meta.each { mk, mv -> copy[mk] = _nf_rehydrate_node(mv, flist) }
        return copy
    }
    return meta
}

def _nf_rehydrate(meta, rawFiles) {
    def flist = (rawFiles instanceof List) ? rawFiles : (rawFiles == null ? [] : [rawFiles])
    return _nf_rehydrate_node(meta, flist)
}

def _nf_stage_companions(val, List shLines, List counter) {
    if( val instanceof List )
        return val.collect { item -> _nf_stage_companions(item, shLines, counter) }
    if( val instanceof Map ) {
        if( val.__kind__ == 'File' && val.companions ) {
            def n = counter[0]
            counter[0] = n + 1
            def cdir = '.sophios_comp_' + n
            def primRel = cdir + '/' + val.basename
            def srcExpr = val.path.toString().startsWith('/') ? _nf_sh(val.path) : '"$PWD"/' + _nf_sh(val.path)
            shLines.add('mkdir -p ' + _nf_sh(cdir))
            shLines.add('ln -s -- ' + srcExpr + ' ' + _nf_sh(primRel))
            def newComps = val.companions.collect { pair ->
                def cf = pair[1]
                def cRel = cdir + '/' + cf.basename
                def cSrc = cf.path.toString().startsWith('/') ? _nf_sh(cf.path) : '"$PWD"/' + _nf_sh(cf.path)
                shLines.add('ln -s -- ' + cSrc + ' ' + _nf_sh(cRel))
                [pair[0], cf + ['path': cRel]]
            }
            return val + ['path': primRel, 'companions': newComps]
        }
        def copy = [:]
        val.each { mk, mv -> copy[mk] = _nf_stage_companions(mv, shLines, counter) }
        return copy
    }
    return val
}

def _nf_split_ext(String name) {
    def dot = name.lastIndexOf('.')
    if( dot <= 0 )
        return [name, '']
    return [name.substring(0, dot), name.substring(dot)]
}

def _nf_port_val(Map env, String port, field, taskObj) {
    if( port == 'runtime' ) {
        if( field == 'cores' )
            return Long.valueOf((taskObj.cpus ?: 1).longValue())
        def mb = (taskObj instanceof Map && taskObj.containsKey('memory_mb')) ?
            taskObj.memory_mb : (taskObj.memory ? taskObj.memory.toMega() : null)
        return Long.valueOf((mb ?: 1024L).longValue())
    }
    def v = env[port]
    if( v instanceof Map && v.containsKey('__tag__') && v.__tag__ == 'Some' )
        v = v.__val__
    if( field != null && v instanceof Map && v.__kind__ == 'Record' )
        return v.fields[field]
    return v
}

def _nf_val_str(val, field) {
    if( val instanceof Map && val.containsKey('__tag__') ) {
        if( val.__tag__ == 'Some' )
            return _nf_val_str(val.__val__, field)
        if( val.__tag__ == 'Null' )
            return 'null'
        return val.__tag__.toString()
    }
    if( val instanceof Map && val.__kind__ == 'File' ) {
        def bn = val.basename.toString()
        if( field == 'basename' )
            return bn
        if( field == 'nameroot' )
            return _nf_split_ext(bn)[0]
        if( field == 'nameext' )
            return _nf_split_ext(bn)[1]
        return val.path.toString()
    }
    if( val instanceof Map && val.__kind__ == 'Directory' ) {
        if( field == 'basename' )
            return val.basename.toString()
        return val.path.toString()
    }
    if( val instanceof Double )
        return _nf_float_str(val)
    if( val instanceof Boolean )
        return val ? 'true' : 'false'
    return val.toString()
}

def _nf_ref_str(Map env, String port, field, taskObj) {
    if( port == 'runtime' )
        return _nf_port_val(env, port, field, taskObj).toString()
    def raw = env[port]
    if( raw instanceof Map && raw.containsKey('__tag__') && raw.__tag__ == 'Some' )
        raw = raw.__val__
    if( field != null && raw instanceof Map && raw.__kind__ == 'Record' )
        return _nf_val_str(raw.fields[field], null)
    return _nf_val_str(raw, field)
}

def _nf_tmpl(List parts, Map env, taskObj) {
    return parts.collect { p ->
        (p instanceof List) ? _nf_ref_str(env, p[0], p[1], taskObj) : p.toString()
    }.join('')
}

def _nf_words(Map w, Map env, taskObj) {
    def kind = w.k
    if( kind == 'Lit' )
        return [w.t.toString()]
    if( kind == 'Hole' )
        return [_nf_ref_str(env, w.p, w.f, taskObj)]
    if( kind == 'Join' )
        return [w.parts.collect { pt -> _nf_words(pt, env, taskObj)[0] }.join('')]
    if( kind == 'Flag' ) {
        def sv = env[w.p]
        if( w.f != null && sv instanceof Map && sv.__kind__ == 'Record' )
            sv = sv.fields[w.f]
        def active = (sv instanceof Boolean && sv) ||
            (sv instanceof Map && sv.__tag__ == 'Some' && sv.__val__ instanceof Boolean && sv.__val__)
        if( !active )
            return []
        return w.ws.collectMany { iw -> _nf_words(iw, env, taskObj) }
    }
    if( kind == 'Opt' ) {
        def sv = env[w.p]
        if( w.f != null && sv instanceof Map && sv.__kind__ == 'Record' )
            sv = sv.fields[w.f]
        if( !(sv instanceof Map && sv.__tag__ == 'Some') )
            return []
        def subEnv = env + [(w.b): sv.__val__]
        return w.ws.collectMany { iw -> _nf_words(iw, subEnv, taskObj) }
    }
    if( kind == 'Rep' ) {
        def sv = env[w.p]
        if( w.f != null && sv instanceof Map && sv.__kind__ == 'Record' )
            sv = sv.fields[w.f]
        return sv.collectMany { elem ->
            def subEnv = env + [(w.b): elem]
            w.ws.collectMany { iw -> _nf_words(iw, subEnv, taskObj) }
        }
    }
    return []
}

def _nf_make_path_val(resolved, Map tspec) {
    def k = tspec.k
    if( k == 'File' ) {
        if( !java.nio.file.Files.isRegularFile(resolved) )
            throw new IllegalStateException('CaptureFailed: expected File at ' + resolved)
        def bn = resolved.getFileName().toString()
        def comps = tspec.comps.collect { sfx ->
            def cp = resolved.getParent().resolve(bn + sfx)
            if( !java.nio.file.Files.isRegularFile(cp) )
                throw new IllegalStateException('CaptureFailed: missing companion ' + cp)
            [sfx, ['__kind__': 'File', 'path': cp.toString(), 'basename': cp.getFileName().toString(), 'fmt': null, 'enc': null, 'companions': []]]
        }
        def outFmt = tspec.fmts ? tspec.fmts[0] : tspec.fmt
        return ['__kind__': 'File', 'path': resolved.toString(), 'basename': bn, 'fmt': outFmt, 'enc': tspec.enc, 'companions': comps]
    }
    if( !java.nio.file.Files.isDirectory(resolved) )
        throw new IllegalStateException('CaptureFailed: expected Directory at ' + resolved)
    return ['__kind__': 'Directory', 'path': resolved.toString(), 'basename': resolved.getFileName().toString(), 'fmt': tspec.fmt]
}

def _nf_utf8_cmp(String a, String b) {
    return java.util.Arrays.compareUnsigned(
        a.getBytes(java.nio.charset.StandardCharsets.UTF_8),
        b.getBytes(java.nio.charset.StandardCharsets.UTF_8)
    )
}

def _nf_escape_glob(String pat) {
    return pat.replace('{', '\\{').replace('}', '\\}')
}

def _nf_glob_matches(workDir, String rawPat) {
    def pat = rawPat == '/' ? '/' : rawPat.replaceAll('/+$', '')
    if( pat == '.' )
        return [['.', workDir]]
    def hasMeta = pat.contains('*') || pat.contains('?') || pat.contains('[')
    if( !hasMeta ) {
        def direct = workDir.resolve(pat)
        if( java.nio.file.Files.exists(direct) )
            return [[pat.replace('\\', '/'), direct]]
        return []
    }
    def fs = workDir.getFileSystem()
    def matcher = fs.getPathMatcher('glob:' + _nf_escape_glob(pat))
    def patSegs = pat.split('/', -1) as List
    def matches = []
    java.nio.file.Files.walk(workDir, java.nio.file.FileVisitOption.FOLLOW_LINKS).withCloseable { stream ->
        stream.iterator().toList().each { cand ->
            if( !cand.equals(workDir) ) {
                def rel = workDir.relativize(cand)
                def segs = (0..<rel.getNameCount()).collect { idx -> rel.getName(idx).toString() }
                def relPosix = segs.join('/')
                def internal = relPosix == '.exitcode' || relPosix.startsWith('.command.') ||
                    relPosix.startsWith('_sophios_in_') || relPosix.startsWith('.sophios_')
                def hiddenBlocked = (0..<segs.size()).any { idx ->
                    segs[idx].startsWith('.') && (idx >= patSegs.size() || !patSegs[idx].startsWith('.'))
                }
                if( !internal && !hiddenBlocked && matcher.matches(fs.getPath(relPosix)) )
                    matches.add([relPosix, cand])
            }
        }
    }
    return matches.sort { a, b -> _nf_utf8_cmp(a[0], b[0]) }
}

def _nf_capture_one(workDir, Map cap, Map env, taskObj = [:]) {
    def ck = cap.ck
    def tspec = cap.tspec
    if( ck == 'Stdout' || ck == 'Stderr' ) {
        def fname = _nf_tmpl(cap.tmpl, env, taskObj)
        return _nf_make_path_val(workDir.resolve(fname), tspec)
    }
    if( ck == 'Path' ) {
        def rawRel = _nf_tmpl(cap.tmpl, env, taskObj)
        def rel = rawRel == '/' ? '/' : rawRel.replaceAll('/+$', '')
        return _nf_make_path_val(workDir.resolve(rel), tspec)
    }
    if( ck == 'TextOf' ) {
        def rel = _nf_tmpl(cap.tmpl, env, taskObj)
        def p = workDir.resolve(rel)
        if( !java.nio.file.Files.isRegularFile(p) )
            throw new IllegalStateException('CaptureFailed: missing TextOf file ' + rel)
        def raw = java.nio.file.Files.readAllBytes(p)
        if( raw.length > 65536 )
            throw new IllegalStateException('CaptureFailed: TextOf > 64KiB')
        try {
            return java.nio.charset.StandardCharsets.UTF_8.newDecoder()
                .decode(java.nio.ByteBuffer.wrap(raw)).toString()
        } catch( java.nio.charset.CharacterCodingException err ) {
            throw new IllegalStateException('CaptureFailed: invalid UTF-8')
        }
    }
    def pat = _nf_tmpl(cap.tmpl, env, taskObj)
    def matches = _nf_glob_matches(workDir, pat)
    if( tspec.k == 'List' )
        return matches.collect { row -> _nf_make_path_val(row[1], tspec.elem) }
    if( tspec.k == 'Sum' ) {
        if( matches.isEmpty() )
            return ['__tag__': 'Null', '__val__': ['__kind__': 'Record', 'fields': [:]]]
        if( matches.size() == 1 )
            return ['__tag__': 'Some', '__val__': _nf_make_path_val(matches[0][1], tspec.arms['Some'])]
        throw new IllegalStateException('CaptureFailed: ambiguous Opt glob matched ' + matches.size())
    }
    if( matches.size() != 1 )
        throw new IllegalStateException('CaptureFailed: expected 1 match for ' + pat + ', got ' + matches.size())
    return _nf_make_path_val(matches[0][1], tspec)
}

def _nf_finish_task(workDir, rawMeta, rawFiles, List stageSpecs, List outSpecs, boolean tolerated, taskObj = [:]) {
    if( tolerated && java.nio.file.Files.isRegularFile(workDir.resolve('.sophios_tolerated_rc')) )
        return ['__tag__': 'Null', '__val__': ['__kind__': 'Record', 'fields': [:]]]
    def env = _nf_rehydrate(rawMeta, rawFiles)
    stageSpecs.each { st ->
        if( st.sk == 'Input' ) {
            def tgt = _nf_tmpl(st.as_name, env, taskObj)
            def cur = env[st.port]
            if( cur instanceof Map && (cur.__kind__ == 'File' || cur.__kind__ == 'Directory') )
                env = env + [(st.port): (cur + ['path': tgt])]
        }
    }
    def outFields = [:]
    outSpecs.each { os ->
        outFields[os.name] = _nf_capture_one(workDir, os, env, taskObj)
    }
    def rec = ['__kind__': 'Record', 'fields': outFields]
    return tolerated ? ['__tag__': 'Some', '__val__': rec] : rec
}

def _nf_canon_double(val) {
    double d = val.doubleValue()
    return Double.doubleToRawLongBits(d) == Long.MIN_VALUE ? 0.0d : d
}

def _nf_cmp(String op, lv, rv) {
    if( lv instanceof Double && rv instanceof Double ) {
        int c = Double.compare(_nf_canon_double(lv), _nf_canon_double(rv))
        if( op == '==' ) return c == 0
        if( op == '!=' ) return c != 0
        if( op == '<' )  return c < 0
        if( op == '<=' ) return c <= 0
        if( op == '>' )  return c > 0
        return c >= 0
    }
    if( lv instanceof Long && rv instanceof Long ) {
        int c = Long.compare(lv.longValue(), rv.longValue())
        if( op == '==' ) return c == 0
        if( op == '!=' ) return c != 0
        if( op == '<' )  return c < 0
        if( op == '<=' ) return c <= 0
        if( op == '>' )  return c > 0
        return c >= 0
    }
    if( op == '==' )
        return lv == rv
    return lv != rv
}

def _nf_index(target, idx) {
    if( target instanceof List ) {
        def i = idx.longValue()
        if( i < 0L || i >= target.size() )
            throw new IllegalStateException('INDEX_OUT_OF_BOUNDS')
        return target[i.intValue()]
    }
    def entries = target.entries
    def k = idx.toString()
    if( !entries.containsKey(k) )
        throw new IllegalStateException('KEY_NOT_FOUND')
    return entries[k]
}

def _nf_zip(List seqs) {
    def n = seqs[0].size()
    if( seqs.drop(1).any { s -> s.size() != n } )
        throw new IllegalStateException('LENGTH_MISMATCH')
    return (0..<n).collect { rowIdx ->
        def f = [:]
        (0..<seqs.size()).each { col -> f['_' + col] = seqs[col][rowIdx] }
        ['__kind__': 'Record', 'fields': f]
    }
}

def _nf_product(List seqs) {
    def combos = [[]]
    seqs.each { seq ->
        combos = combos.collectMany { prefix ->
            seq.collect { item -> prefix + [item] }
        }
    }
    return combos.collect { combo ->
        def f = [:]
        (0..<combo.size()).each { col -> f['_' + col] = combo[col] }
        ['__kind__': 'Record', 'fields': f]
    }
}

def _nf_group_by(List recs, String keyField) {
    def groups = [:]
    recs.each { rec ->
        def kv = rec.fields[keyField]
        if( !groups.containsKey(kv) )
            groups[kv] = []
        groups[kv].add(rec)
    }
    return groups.collect { kv, bucket ->
        ['__kind__': 'Record', 'fields': ['items': bucket, 'key': kv]]
    }
}

def _nf_join_recs(List lefts, List rights, String lk, String rk) {
    def rIndex = [:]
    rights.each { r ->
        def kv = r.fields[rk]
        if( !rIndex.containsKey(kv) )
            rIndex[kv] = []
        rIndex[kv].add(r)
    }
    return lefts.collectMany { l ->
        def kv = l.fields[lk]
        (rIndex[kv] ?: []).collect { r ->
            ['__kind__': 'Record', 'fields': ['key': kv, 'left': l, 'right': r]]
        }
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
    file(src.toString(), glob: false).copyTo(dst)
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

def _nf_publish_dir(src, outDir, Map copies, Set taken, boolean replaceExisting) {
    def existing = _nf_find_published(src, copies)
    if( existing != null )
        return existing
    def base = src.getFileName().toString()
    def targetDir = _nf_alloc_target_dir([base], outDir, taken)
    def dst = _nf_copy_one(src, targetDir.resolve(base), replaceExisting)
    copies[src] = dst
    return dst
}

def _nf_publish_file_group(Map val, outDir, Map copies, Set taken, boolean replaceExisting) {
    def src = java.nio.file.Paths.get(val.path.toString()).toAbsolutePath().normalize()
    def dst = _nf_find_published(src, copies)
    if( dst == null ) {
        def base = val.basename.toString()
        def groupNames = [base] + val.companions.collect { pair -> pair[1].basename.toString() }
        dst = _nf_copy_one(src, _nf_alloc_target_dir(groupNames, outDir, taken).resolve(base), replaceExisting)
        copies[src] = dst
    }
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

def _nf_collect_dirs(val, List acc) {
    if( val instanceof List )
        val.each { item -> _nf_collect_dirs(item, acc) }
    else if( val instanceof Map ) {
        if( val.__kind__ == 'Directory' )
            acc.add(java.nio.file.Paths.get(val.path.toString()).toAbsolutePath().normalize())
        else if( val.__kind__ != 'File' )
            val.values().each { v -> _nf_collect_dirs(v, acc) }
    }
}

def _nf_to_wire(val, outDir, Map copies, Set taken, boolean service, boolean replaceExisting) {
    if( val instanceof Double ) {
        def d = val.doubleValue()
        if( d == 0.0d && Math.copySign(1.0d, d) < 0 )
            return service ? 0.0d : '-0.0'
        return val
    }
    if( val instanceof List )
        return val.collect { item -> _nf_to_wire(item, outDir, copies, taken, service, replaceExisting) }
    if( val instanceof Map ) {
        if( val.__kind__ == 'File' ) {
            def pub = _nf_publish_file_group(val, outDir, copies, taken, replaceExisting)
            def dst = pub[0]
            def comps = pub[1]
            if( service )
                return ['class': 'File', 'path': dst.toString()]
            def res = ['class': 'File', 'path': dst.toString(), 'basename': val.basename]
            if( val.fmt != null )
                res['format'] = val.fmt
            if( val.enc != null )
                res['encoding'] = val.enc
            if( comps )
                res['companions'] = comps
            return res
        }
        if( val.__kind__ == 'Directory' ) {
            def src = java.nio.file.Paths.get(val.path.toString()).toAbsolutePath().normalize()
            def dst = _nf_publish_dir(src, outDir, copies, taken, replaceExisting)
            if( service )
                return ['class': 'Directory', 'path': dst.toString()]
            def res = ['class': 'Directory', 'path': dst.toString(), 'basename': val.basename]
            if( val.fmt != null )
                res['format'] = val.fmt
            return res
        }
        if( val.__kind__ == 'Map' ) {
            def out = [:]
            val.entries.each { mk, mv -> out[mk] = _nf_to_wire(mv, outDir, copies, taken, service, replaceExisting) }
            return ['__kind__': 'Map', 'entries': out]
        }
        if( val.__kind__ == 'Record' ) {
            def out = [:]
            val.fields.each { fn, fv -> out[fn] = _nf_to_wire(fv, outDir, copies, taken, service, replaceExisting) }
            return out
        }
        if( val.containsKey('__tag__') ) {
            if( service && val.__tag__ == 'Null' )
                return null
            return [
                '__tag__': val.__tag__,
                '__val__': _nf_to_wire(val.__val__, outDir, copies, taken, service, replaceExisting)
            ]
        }
        if( val.__kind__ == 'Dyn' )
            return [
                '__kind__': 'Dyn',
                'spec': val.spec,
                '__val__': _nf_to_wire(val.__val__, outDir, copies, taken, service, replaceExisting)
            ]
    }
    return val
}

def _nf_to_opaque_item(val, Map abi) {
    if( val instanceof Map && val.containsKey('__tag__') ) {
        def tag = val.__tag__.toString()
        if( tag == 'Null' )
            return abi.k == 'path' ? [] : null
        def inner = val.__val__
        if( tag != 'Some' && inner instanceof Map && inner.__kind__ == 'Record' && inner.fields.isEmpty() )
            return tag
        return _nf_to_opaque_item(inner, abi)
    }
    if( val instanceof Map && val.__kind__ == 'Dyn' )
        return _nf_to_opaque_item(val.__val__, abi)
    if( val instanceof Map && (val.__kind__ == 'File' || val.__kind__ == 'Directory') )
        return file(val.path.toString(), glob: false, checkIfExists: true)
    if( val instanceof Map && val.__kind__ == 'Map' ) {
        def out = [:]
        val.entries.each { mk, mv -> out[mk] = _nf_to_opaque_item(mv, ['k': 'val']) }
        return out
    }
    if( val instanceof Map && val.__kind__ == 'Record' ) {
        def out = [:]
        val.fields.each { fk, fv -> out[fk] = _nf_to_opaque_item(fv, ['k': 'val']) }
        return out
    }
    if( val instanceof List )
        return val.collect { elem -> _nf_to_opaque_item(elem, abi) }
    return val
}

def _nf_to_opaque(Map portVals, Map chanAbi) {
    if( chanAbi.k == 'tuple' )
        return chanAbi.items.collect { item -> _nf_to_opaque_item(portVals[item.port], item) }
    return _nf_to_opaque_item(portVals[chanAbi.port], chanAbi)
}

def _nf_dyn_from_groovy(raw) {
    if( raw instanceof Boolean )
        return [['k': 'Bool'], raw]
    if( raw instanceof Integer || raw instanceof Long || raw instanceof BigInteger )
        return [['k': 'Int'], _nf_check_long(raw)]
    if( raw instanceof Float || raw instanceof Double || raw instanceof BigDecimal )
        return [['k': 'Float'], Double.valueOf(raw.doubleValue())]
    if( raw instanceof java.nio.file.Path ) {
        def isDir = java.nio.file.Files.isDirectory(raw)
        def ts = isDir ? ['k': 'Dir', 'fmt': null, 'of': null] : ['k': 'File', 'fmt': null, 'enc': null, 'comps': []]
        return [ts, _nf_make_path_val(raw, ts)]
    }
    if( raw instanceof List ) {
        def pairs = raw.collect { item -> _nf_dyn_from_groovy(item) }
        def elemSpec = pairs.isEmpty() ? ['k': 'Any'] :
            (pairs.every { p -> p[0] == pairs[0][0] } ? pairs[0][0] : ['k': 'Any'])
        def vals = elemSpec.k == 'Any' ?
            pairs.collect { p -> ['__kind__': 'Dyn', 'spec': p[0], '__val__': p[1]] } :
            pairs.collect { p -> p[1] }
        return [['k': 'List', 'elem': elemSpec], vals]
    }
    if( raw instanceof Map ) {
        def pairs = [:]
        raw.each { mk, mv -> pairs[mk.toString()] = _nf_dyn_from_groovy(mv) }
        def specs = pairs.values().collect { p -> p[0] }
        def valSpec = specs.isEmpty() ? ['k': 'Any'] :
            (specs.every { s -> s == specs[0] } ? specs[0] : ['k': 'Any'])
        def entries = [:]
        pairs.keySet().sort().each { mk ->
            def p = pairs[mk]
            entries[mk] = valSpec.k == 'Any' ? ['__kind__': 'Dyn', 'spec': p[0], '__val__': p[1]] : p[1]
        }
        return [['k': 'Map', 'val': valSpec], ['__kind__': 'Map', 'entries': entries]]
    }
    return [['k': 'String'], raw == null ? '' : raw.toString()]
}

def _nf_from_opaque(rawVal, Map abi, Map tspec) {
    def k = tspec.k
    if( abi.k == 'tuple' && k == 'Record' ) {
        def seq = (rawVal instanceof List) ? rawVal : [rawVal]
        def fields = [:]
        (0..<abi.items.size()).each { idx ->
            def itAbi = abi.items[idx]
            def fn = itAbi.name.toString()
            fields[fn] = _nf_from_opaque(seq[idx], itAbi, tspec.fields[fn])
        }
        return ['__kind__': 'Record', 'fields': fields]
    }
    if( k == 'File' || k == 'Dir' ) {
        def single = (rawVal instanceof List && rawVal.size() == 1) ? rawVal[0] : rawVal
        if( single instanceof List )
            throw new IllegalStateException('CaptureFailed: expected single path, got ' + single.size())
        return _nf_make_path_val(java.nio.file.Paths.get(single.toString()), tspec)
    }
    if( k == 'List' ) {
        def xs = (rawVal instanceof List) ? rawVal : (rawVal == null ? [] : [rawVal])
        def elemAbi = ['k': abi.k == 'tuple' ? 'val' : abi.k]
        return xs.collect { elem -> _nf_from_opaque(elem, elemAbi, tspec.elem) }
    }
    if( k == 'Map' ) {
        def rawMap = (rawVal instanceof Map && rawVal.__kind__ == 'Map') ? rawVal.entries : rawVal
        def out = [:]
        rawMap.keySet().sort().each { mk -> out[mk.toString()] = _nf_from_opaque(rawMap[mk], ['k': 'val'], tspec.val) }
        return ['__kind__': 'Map', 'entries': out]
    }
    if( k == 'Record' ) {
        if( tspec.fields.isEmpty() )
            return ['__kind__': 'Record', 'fields': [:]]
        def rawRec = (rawVal instanceof Map && rawVal.__kind__ == 'Record') ? rawVal.fields : rawVal
        def out = [:]
        tspec.fields.each { fn, fs -> out[fn] = _nf_from_opaque(rawRec[fn], ['k': 'val'], fs) }
        return ['__kind__': 'Record', 'fields': out]
    }
    if( k == 'Sum' ) {
        def arms = tspec.arms
        if( arms.keySet() == (['Null', 'Some'] as Set) ) {
            def isEmptyPath = abi.k == 'path' && rawVal instanceof List && rawVal.isEmpty()
            if( rawVal == null || isEmptyPath )
                return ['__tag__': 'Null', '__val__': ['__kind__': 'Record', 'fields': [:]]]
            return ['__tag__': 'Some', '__val__': _nf_from_opaque(rawVal, abi, arms['Some'])]
        }
        def tag = null
        if( rawVal instanceof Boolean && arms.containsKey('Bool') ) tag = 'Bool'
        else if( (rawVal instanceof Integer || rawVal instanceof Long || rawVal instanceof BigInteger) && arms.containsKey('Int') ) tag = 'Int'
        else if( (rawVal instanceof Float || rawVal instanceof Double || rawVal instanceof BigDecimal) && arms.containsKey('Float') ) tag = 'Float'
        else if( rawVal instanceof java.nio.file.Path ) {
            def want = java.nio.file.Files.isDirectory(rawVal) ? 'Dir' : 'File'
            if( arms.containsKey(want) ) tag = want
        } else if( rawVal instanceof List && arms.containsKey('List') ) tag = 'List'
        else if( rawVal instanceof Map && arms.containsKey('Map') ) tag = 'Map'
        else if( rawVal instanceof String && arms.containsKey(rawVal) && arms[rawVal].k == 'Record' && arms[rawVal].fields.isEmpty() )
            return ['__tag__': rawVal, '__val__': ['__kind__': 'Record', 'fields': [:]]]
        else if( arms.containsKey('String') ) tag = 'String'
        if( tag != null )
            return ['__tag__': tag, '__val__': _nf_from_opaque(rawVal, abi, arms[tag])]
        return _nf_in(rawVal, tspec)
    }
    if( k == 'Any' ) {
        if( rawVal instanceof Map && rawVal.__kind__ == 'Dyn' )
            return rawVal
        def dp = _nf_dyn_from_groovy(rawVal)
        return ['__kind__': 'Dyn', 'spec': dp[0], '__val__': dp[1]]
    }
    return _nf_in(rawVal, tspec)
}

def _nf_pair_opaque_out(List cids, List outs, Map abi, Map tspec) {
    if( cids.isEmpty() )
        return []
    if( abi.optional ) {
        if( outs.isEmpty() )
            return [[cids[0], ['__tag__': 'Null', '__val__': ['__kind__': 'Record', 'fields': [:]]]]]
        return [[cids[0], ['__tag__': 'Some', '__val__': _nf_from_opaque(outs[0], abi, tspec.arms['Some'])]]]
    }
    if( outs.size() != cids.size() )
        throw new IllegalStateException('CaptureFailed: opaque output count ' + outs.size() + ' != ' + cids.size())
    return (0..<cids.size()).collect { idx -> [cids[idx], _nf_from_opaque(outs[idx], abi, tspec)] }
}
