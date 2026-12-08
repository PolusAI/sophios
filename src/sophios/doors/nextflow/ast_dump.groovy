import groovy.json.JsonOutput
import nextflow.script.ast.*
import nextflow.script.control.ScriptParser
import nextflow.util.Duration
import nextflow.util.MemoryUnit
import org.codehaus.groovy.ast.*
import org.codehaus.groovy.ast.expr.*
import org.codehaus.groovy.ast.stmt.*

final Set<String> RUNTIME_HELPERS = [
    '_nf_sh', '_nf_typed', '_nf_widen', '_nf_cmp_cid', '_nf_float_str',
    '_nf_check_long', '_nf_param_camel', '_nf_has_param', '_nf_get_param',
    '_nf_in', '_nf_subformat', '_nf_has_type', '_nf_unbox',
    '_nf_dehydrate_node', '_nf_dehydrate', '_nf_rehydrate_node', '_nf_rehydrate',
    '_nf_stage_companions', '_nf_split_ext', '_nf_port_val', '_nf_val_str',
    '_nf_ref_str', '_nf_tmpl', '_nf_words', '_nf_make_path_val', '_nf_utf8_cmp',
    '_nf_escape_glob', '_nf_glob_matches', '_nf_capture_one', '_nf_finish_task',
    '_nf_canon_double', '_nf_cmp', '_nf_index', '_nf_zip', '_nf_product',
    '_nf_group_by', '_nf_join_recs', '_nf_copy_one', '_nf_alloc_target_dir',
    '_nf_find_published', '_nf_publish_dir', '_nf_publish_file_group',
    '_nf_collect_dirs', '_nf_to_wire', '_nf_to_opaque_item', '_nf_to_opaque',
    '_nf_dyn_from_groovy', '_nf_from_opaque', '_nf_pair_opaque_out'
] as Set

def dumpType(ClassNode cn, int depth = 0) {
    if (cn == null || depth > 4) return null
    def gens = cn.genericsTypes?.collect { gt ->
        gt.wildcard ? [name: '?', full: '?', nullable: false, generics: []] : dumpType(gt.type, depth + 1)
    } ?: []
    def nullable = Boolean.TRUE == cn.getNodeMetaData(ASTNodeMarker.NULLABLE)
    return [name: cn.nameWithoutPackage, full: cn.name, nullable: nullable, generics: gens]
}

def dumpParam(Parameter p, int depth = 0) {
    if (p == null) return null
    if (p instanceof TupleParameter) {
        return [
            k: 'TupleParam',
            type: dumpType(p.type),
            components: p.components.collect { dumpParam(it, depth + 1) }
        ]
    }
    return [
        k: 'Param',
        name: p.name,
        type: dumpType(p.type),
        default_expr: dumpExpr(p.initialExpression, depth + 1)
    ]
}

def dumpExpr(Expression expr, int depth = 0) {
    if (expr == null || expr instanceof EmptyExpression || depth > 48) return null
    switch (expr) {
        case ConstantExpression:
            def cv = expr.value
            def safeVal = (cv == null || cv instanceof Boolean || cv instanceof Number || cv instanceof String) ? cv : cv.toString()
            return [k: 'Const', v: safeVal, t: expr.type?.name]
        case VariableExpression:
            return [k: 'Var', name: expr.name, t: expr.type?.name]
        case ClassExpression:
            return [k: 'Class', name: expr.type?.nameWithoutPackage, full: expr.type?.name]
        case GStringExpression:
            return [
                k: 'GStr',
                strings: expr.strings.collect { it.value.toString() },
                values: expr.values.collect { dumpExpr(it, depth + 1) }
            ]
        case PropertyExpression:
            return [
                k: 'Prop',
                safe: expr.isSafe(),
                obj: dumpExpr(expr.objectExpression, depth + 1),
                prop: dumpExpr(expr.property, depth + 1)
            ]
        case MethodCallExpression:
            return [
                k: 'Call',
                implicit_this: expr.isImplicitThis(),
                obj: dumpExpr(expr.objectExpression, depth + 1),
                method: expr.methodAsString,
                args: dumpExpr(expr.arguments, depth + 1)
            ]
        case StaticMethodCallExpression:
            return [
                k: 'StaticCall',
                owner: expr.ownerType?.nameWithoutPackage,
                method: expr.method,
                args: dumpExpr(expr.arguments, depth + 1)
            ]
        case ArgumentListExpression:
            return [k: 'Args', items: expr.expressions.collect { dumpExpr(it, depth + 1) }]
        case TupleExpression:
            return [k: 'Tuple', items: expr.expressions.collect { dumpExpr(it, depth + 1) }]
        case NamedArgumentListExpression:
            return [
                k: 'NamedArgs',
                entries: expr.mapEntryExpressions.collect {
                    [key: dumpExpr(it.keyExpression, depth + 1), val: dumpExpr(it.valueExpression, depth + 1)]
                }
            ]
        case MapExpression:
            return [
                k: 'Map',
                entries: expr.mapEntryExpressions.collect {
                    [key: dumpExpr(it.keyExpression, depth + 1), val: dumpExpr(it.valueExpression, depth + 1)]
                }
            ]
        case ListExpression:
            return [k: 'List', items: expr.expressions.collect { dumpExpr(it, depth + 1) }]
        case CastExpression:
            return [k: 'Cast', type: dumpType(expr.type), expr: dumpExpr(expr.expression, depth + 1)]
        case TernaryExpression:
            return [
                k: 'Ternary',
                cond: dumpExpr(expr.booleanExpression?.expression ?: expr.booleanExpression, depth + 1),
                if_true: dumpExpr(expr.trueExpression, depth + 1),
                if_false: dumpExpr(expr.falseExpression, depth + 1)
            ]
        case BooleanExpression:
            return dumpExpr(expr.expression, depth + 1)
        case NotExpression:
            return [k: 'Not', expr: dumpExpr(expr.expression, depth + 1)]
        case UnaryMinusExpression:
            return [k: 'Neg', expr: dumpExpr(expr.expression, depth + 1)]
        case UnaryPlusExpression:
            return dumpExpr(expr.expression, depth + 1)
        case AssignmentExpression:
        case DeclarationExpression:
        case BinaryExpression:
            return [
                k: expr.getClass().simpleName,
                op: expr.operation?.text,
                left: dumpExpr(expr.leftExpression, depth + 1),
                right: dumpExpr(expr.rightExpression, depth + 1)
            ]
        case ClosureExpression:
            return [
                k: 'Closure',
                params: expr.parameters?.collect { dumpParam(it, depth + 1) } ?: [],
                code: dumpStmt(expr.code, depth + 1)
            ]
        default:
            return [k: expr.getClass().simpleName, text: expr.text]
    }
}

def dumpStmt(Statement stmt, int depth = 0) {
    if (stmt == null || stmt instanceof EmptyStatement || depth > 48) return []
    switch (stmt) {
        case BlockStatement:
            return stmt.statements.collectMany { s ->
                def d = dumpStmt(s, depth + 1)
                (d instanceof List) ? d : [d]
            }
        case ExpressionStatement:
            return [[
                k: 'ExprStmt',
                line: stmt.lineNumber,
                col: stmt.columnNumber,
                label: stmt.statementLabel,
                expr: dumpExpr(stmt.expression, depth + 1)
            ]]
        case ReturnStatement:
            return [[
                k: 'ReturnStmt',
                line: stmt.lineNumber,
                col: stmt.columnNumber,
                label: stmt.statementLabel,
                expr: dumpExpr(stmt.expression, depth + 1)
            ]]
        case IfStatement:
            return [[
                k: 'IfStmt',
                line: stmt.lineNumber,
                cond: dumpExpr(stmt.booleanExpression?.expression, depth + 1),
                if_block: dumpStmt(stmt.ifBlock, depth + 1),
                else_block: dumpStmt(stmt.elseBlock, depth + 1)
            ]]
        default:
            return [[k: stmt.getClass().simpleName, line: stmt.lineNumber]]
    }
}

// Nextflow's own parsers give a constant `memory` in bytes and a constant `time` in milliseconds.
def dumpDirectives(Statement stmt) {
    def dumped = dumpStmt(stmt)
    dumped.each { st ->
        def expr = st.expr
        def arg = (expr?.k == 'Call' && expr.args?.k == 'Args' && expr.args.items) ? expr.args.items[0] : null
        if (arg?.k != 'Const' || !(arg.v instanceof String || arg.v instanceof Number)) return
        try {
            if (expr.method == 'memory') {
                expr.memory_bytes = (arg.v instanceof Number ? new MemoryUnit(arg.v as long) : new MemoryUnit(arg.v)).toBytes()
            } else if (expr.method == 'time') {
                expr.time_millis = (arg.v instanceof Number ? new Duration(arg.v as long) : new Duration(arg.v)).toMillis()
            }
        } catch (Exception ignored) {
            // an invalid constant stays unreported, so the importer declines it
        }
    }
    return dumped
}

def sliceLines(List<String> lines, int startLine, int endLine) {
    if (lines == null || lines.isEmpty() || startLine < 1 || endLine < startLine) return ''
    int lo = Math.max(0, startLine - 1)
    int hi = Math.min(lines.size(), endLine)
    return lines.subList(lo, hi).join('\n')
}

def resolveIncludePath(File curFile, String rawSource) {
    if (rawSource == null) return null
    def cand = new File(curFile.parentFile, rawSource)
    if (cand.isFile()) return cand.canonicalPath
    def candNf = new File(curFile.parentFile, rawSource + '.nf')
    if (candNf.isFile()) return candNf.canonicalPath
    def candMain = new File(new File(curFile.parentFile, rawSource), 'main.nf')
    if (candMain.isFile()) return candMain.canonicalPath
    return null
}

def dumpModule(File file, ScriptNode sn, Set<String> runtimeHelpers) {
    if (sn == null) return null
    List<String> srcLines = file.isFile() ? file.getText('UTF-8').readLines() : []
    return [
        path: file.canonicalPath,
        typing: sn.isTypingEnabled(),
        flags: sn.featureFlags?.collect {
            [name: it.name, value: dumpExpr(it.value), line: it.lineNumber, col: it.columnNumber]
        } ?: [],
        params_v1: sn.paramsV1?.collect {
            [target: dumpExpr(it.target), value: dumpExpr(it.value), line: it.lineNumber]
        } ?: [],
        params_v2: sn.params?.declarations?.collect { dumpParam(it) } ?: [],
        records: sn.types?.collect { cn ->
            [
                name: cn.nameWithoutPackage,
                fields: cn.fields?.collect { f -> [name: f.name, type: dumpType(f.type)] } ?: []
            ]
        } ?: [],
        includes: sn.includes?.collect { inc ->
            def rawSrc = inc.source?.value?.toString()
            [
                raw_source: rawSrc,
                source_path: resolveIncludePath(file, rawSrc),
                line: inc.lineNumber,
                entries: inc.entries.collect { e ->
                    [name: e.name, alias: e.alias, target_cls: e.target?.getClass()?.simpleName]
                }
            ]
        } ?: [],
        functions: sn.functions?.findAll { fn -> !runtimeHelpers.contains(fn.name) }?.collect { fn ->
            [
                name: fn.name,
                line: fn.lineNumber,
                params: fn.parameters?.collect { dumpParam(it) } ?: [],
                code: dumpStmt(fn.code)
            ]
        } ?: [],
        processes: sn.processes?.collect { p ->
            def rawText = sliceLines(srcLines, p.lineNumber, p.lastLineNumber)
            if (p instanceof ProcessNodeV1) {
                [
                    ver: 'v1', name: p.name, line: p.lineNumber, col: p.columnNumber, end_line: p.lastLineNumber,
                    type: p.type, raw_source: rawText,
                    directives: dumpDirectives(p.directives), inputs: dumpStmt(p.inputs), outputs: dumpStmt(p.outputs),
                    when: dumpExpr(p.when), exec: dumpStmt(p.exec)
                ]
            } else if (p instanceof ProcessNodeV2) {
                [
                    ver: 'v2', name: p.name, line: p.lineNumber, col: p.columnNumber, end_line: p.lastLineNumber,
                    type: p.type, raw_source: rawText,
                    directives: dumpDirectives(p.directives), inputs: p.inputs.collect { dumpParam(it) },
                    stagers: dumpStmt(p.stagers), outputs: dumpStmt(p.outputs),
                    when: dumpExpr(p.when), exec: dumpStmt(p.exec)
                ]
            }
        } ?: [],
        workflows: sn.workflows?.collect { w ->
            [
                name: w.name, entry: w.isEntry(), line: w.lineNumber, col: w.columnNumber,
                end_line: w.lastLineNumber,
                raw_source: sliceLines(srcLines, w.lineNumber, w.lastLineNumber),
                takes: w.parameters?.collect { dumpParam(it) } ?: [],
                main: dumpStmt(w.main), emits: dumpStmt(w.emits), publishers: dumpStmt(w.publishers)
            ]
        } ?: [],
        output_block: sn.outputs ? [line: sn.outputs.lineNumber, end_line: sn.outputs.lastLineNumber] : null,
        outputs: sn.outputs?.declarations?.collect { o ->
            [name: o.name, type: dumpType(o.type), line: o.lineNumber, body: dumpStmt(o.body)]
        } ?: []
    ]
}

def entryFile = new File(args[0]).canonicalFile
def errs = []
def modules = [:]
// Arguments after the script are `memory=<text>` or `time=<text>` values from the project's config.
// Nextflow's own parsers give bytes and milliseconds; a value they reject stays unreported.
def units = [:]
args.drop(1).each { text ->
    def (kind, value) = text.split('=', 2)
    try {
        if (kind == 'memory') {
            units[text] = (value ==~ /\d+/ ? new MemoryUnit(value as long) : new MemoryUnit(value)).toBytes()
        } else if (kind == 'time') {
            units[text] = (value ==~ /\d+/ ? new Duration(value as long) : new Duration(value)).toMillis()
        }
    } catch (Exception ignored) {
        // the importer leaves an unreported value out
    }
}
try {
    def parser = new ScriptParser(entryFile.parentFile.toPath())
    parser.parse(entryFile)
    parser.analyze()
    parser.compiler().getSources().each { uri, src ->
        def srcFile = new File(uri).canonicalFile
        def ec = src.errorCollector
        if (ec?.errors) {
            ec.errors.each { msg ->
                def cause = msg.hasProperty('cause') ? msg.cause : null
                if (cause != null || !(msg.getClass().simpleName == 'ExceptionMessage')) {
                    def errText = cause?.message ?: msg.toString()
                    def ln = cause?.hasProperty('startLine') ? cause.startLine : (cause?.hasProperty('line') ? cause.line : 1)
                    def cl = cause?.hasProperty('startColumn') ? cause.startColumn : 1
                    errs << [
                        file: srcFile.canonicalPath,
                        cls: cause?.getClass()?.simpleName ?: msg.getClass().simpleName,
                        message: errText,
                        line: (ln ?: 1) as int,
                        col: (cl ?: 1) as int
                    ]
                }
            }
        }
        def ast = src.getAST()
        if (ast instanceof ScriptNode) {
            modules[srcFile.canonicalPath] = dumpModule(srcFile, (ScriptNode) ast, RUNTIME_HELPERS)
        }
    }
} catch (Throwable t) {
    errs << [
        file: entryFile.canonicalPath,
        cls: t.getClass().simpleName,
        message: t.message ?: t.toString(),
        line: 1,
        col: 1
    ]
}

println JsonOutput.toJson([
    entry_path: entryFile.canonicalPath,
    errors: errs,
    modules: modules,
    units: units
])
