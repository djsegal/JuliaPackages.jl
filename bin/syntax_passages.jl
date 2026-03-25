const REVISION = "f7631d187504626452bee31f4609bbd0ffbcad16"
@assert VERSION == v"1.13.5" && Base.GIT_VERSION_INFO.commit == REVISION

using Base.JuliaSyntax: @K_str, kind, children, numchildren, source_location, byte_range,
                       sourcetext, SyntaxNode, parseall

function signature_name(node)
    k = kind(node)
    if k in (K"where", K"::", K"parens")
        return numchildren(node) == 0 ? nothing : signature_name(first(children(node)))
    end
    if k == K"call"
        numchildren(node) == 0 && return nothing
        return strip(String(sourcetext(first(children(node)))))
    end
    k in (K"Identifier", K".", K"quote") || return nothing
    return strip(String(sourcetext(node)))
end

function emit_span(tag, node, source_node, file, name)
    line = first(source_location(node))
    range = byte_range(source_node)
    println(file, '\t', tag, '\t', line, '\t', first(range)-1, '\t', last(range), '\t', name)
end

function walk(node, file, counts, top_level=false)
    k = kind(node)
    if k in (K"string", K"cmdstring", K"quote")
        emit_span(k == K"quote" ? "quoted_expression" : "string_literal", node, node, file, "")
        return
    end
    if k == K"module" && top_level && numchildren(node) > 0
        body = last(children(node))
        if kind(body) == K"block" && numchildren(body) > 0
            for statement in children(body)
                kind(statement) == K"public" || continue
                emit_span("public", statement, statement, file, "")
                counts[] += 1
            end
        end
    elseif k == K"function" && numchildren(node) > 0
        signature = first(children(node))
        if (name = signature_name(signature)) !== nothing && !occursin(r"[\r\n\t]", name)
            emit_span("function", node, signature, file, name)
            counts[] += 1
        end
    elseif k in (K"struct", K"abstract", K"primitive") && numchildren(node) > 0
        signature = first(children(node))
        if (name = match(r"^\s*([\p{L}_][\p{L}\p{N}_!]*)", sourcetext(signature))) !== nothing
            emit_span("type", node, signature, file, only(name.captures))
            counts[] += 1
        end
    end
    if numchildren(node) > 0
        for child in children(node)
            walk(child, file, counts, top_level && k == K"toplevel")
        end
    end
end

function parse_file(file)
    text = read(file, String)
    ncodeunits(text) <= 200_000 || throw(ArgumentError("File exceeds the syntax proof cap"))
    root = parseall(SyntaxNode, text; filename=file)
    count = Ref(0)
    walk(root, file, count, true)
    return count[]
end

for file in ARGS
    try
        count = parse_file(file)
        println(stderr, file, '\t', count)
    catch e
        println(stderr, file, '\t', typeof(e))
    end
end
