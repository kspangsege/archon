# This file is part of the Archon project, a suite of C++ libraries.
#
# Copyright (C) 2026 Kristian Spangsege <kristian.spangsege@gmail.com>
#
# Permission is hereby granted, free of charge, to any person obtaining a copy of this
# software and associated documentation files (the "Software"), to deal in the Software
# without restriction, including without limitation the rights to use, copy, modify, merge,
# publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons
# to whom the Software is furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all copies or
# substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR
# PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE
# FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR
# OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
# DEALINGS IN THE SOFTWARE.

from __future__ import annotations

import typing
import abc
import dataclasses
import collections.abc as _cabc
import enum
import bisect
import datetime
import io

import archon.base as _b
import archon.text_pos as _tp
import archon.cpp_preprocess._tokenize as _ct
import archon.cpp_preprocess._unpack as _cu
import archon.cpp_preprocess._directive as _cd
import archon.cpp_preprocess._config as _cc


# Streaming C++26 preprocessor.
#
# Preprocess source code in accordance with C++26 standard. Output is a stream of
# preprocessing tokens not including token types `HEADER_NAME` and `BLOCKED_IDENTIFIER`. End
# of output is marked by an `END_OF_INPUT` token.
#
# The preprocessor operates in a streaming fashion, meaning that it starts generating tokens
# before having seen the end of input.
#
# Note: Since there is no final C++26 standard yet, the implementation is currently
# attempting to align with draft N5050
# (https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2026/n5050.pdf).
#
# Below is the list of places where the implementation of the preprocessor intentionally
# deviates from N5050:
#
#  * Character name lookup for UCN escape sequences on the form `\N{...}` accepts all 5
#    categories defined for `NameAliases.txt` (`correction`, `control`, `alternate`,
#    `figment`, and `abbreviation`). C++26 requires rejection of `abbreviation` and
#    `figment`.
#
#  * C++26 requires use of Unicode 15.1 or later for resolution of UCNs. The preprocessor
#    implementation uses the built-in Python library, `unicodedata`, to resolve UCNs. Using
#    a Python version of 3.13 or later ensures that the Unicode version is sufficiently
#    new. Despite this, the preprocessor is designed to work with Python 3.12 with the
#    caveat that the Unicode version will then be 15 and not 15.1 as required by C++26.
#
def preprocess(root_file_index: int, root_source: Source, app: Application,
               config: _cc.Config | None = None) -> _cabc.Iterator[_ct.Token]:
    return _preprocess(root_file_index, root_source, app, config or _cc.Config())


class Application(abc.ABC):
    # Returns `file_index` of resolved file, or `None` if the file could not be found. The
    # caller generates an error message if the file was not found.
    #
    @abc.abstractmethod
    def resolve_include(self, path: str, resolution_type: _cd.ResolutionType, base_file_index: int, /) -> int | None:
        ...

    @abc.abstractmethod
    def open_file(self, file_index: int) -> Source:
        ...

    # Called with the tokens of the pragma directive minus the `#pragma` part and any
    # whitespace that follows it, and minus any trailing whitespace.
    #
    @abc.abstractmethod
    def handle_pragma(self, tokens: _cabc.Sequence[_ct.Token], pos: _ct.Position, end_pos: _ct.Position, /) -> None:
        ...

    @abc.abstractmethod
    def handle_message(self, type_: MessageType, pos: _ct.Position, message: str, /, *args: typing.Any) -> None:
        ...


class MessageType(enum.Enum):
    ERROR   = enum.auto()
    WARNING = enum.auto()


@dataclasses.dataclass(slots=True, frozen=True)
class Source:
    input_:           typing.TextIO
    position_tracker: PositionTracker


class PositionTracker:
    def __init__(self, path: str) -> None:
        self._text_pos_tracker = _tp.TextPosTracker()
        self._overrides: list[PositionTracker._Override] = [PositionTracker._Override(path, 0, 1)]
        # Line index offset for each override entry
        self._offsets: list[int] = [0]

    def __call__(self, pos_in_file: int) -> ResolvedPosition:
        text_pos = self._text_pos_tracker.get_text_pos(pos_in_file)
        line_index = text_pos.line_no - 1
        i = bisect.bisect_right(self._offsets, line_index) - 1
        override = self._overrides[i]
        line_no = override.line_no_base + (line_index - override.line_index_base)
        return ResolvedPosition(override.path, line_no, text_pos.pos_on_line)

    def add_override(self, path: str | None, line_index_base: int, line_no_base: int) -> None:
        assert line_index_base > self._overrides[-1].line_index_base
        path_2 = path if path is not None else self._overrides[-1].path
        self._overrides.append(PositionTracker._Override(path_2, line_index_base, line_no_base))
        self._offsets.append(line_index_base)

    @property
    def text_pos_tracker(self) -> _tp.TextPosTracker:
        return self._text_pos_tracker

    @property
    def current_line_index(self) -> int:
        return self._text_pos_tracker.current_line_no - 1

    @dataclasses.dataclass(slots=True, frozen=True)
    class _Override:
        path:            str
        line_index_base: int
        line_no_base:    int


@dataclasses.dataclass(slots=True, frozen=True)
class ResolvedPosition:
    path:        str
    line_no:     int
    pos_on_line: int  # Zero based








def _preprocess(root_file_index: int, root_source: Source, app: Application,
                config: _cc.Config) -> _cabc.Iterator[_ct.Token]:
    date = config.date or datetime.datetime.now(datetime.UTC)
    macro_registry: dict[str, _Macro] = {}
    builtin_macros: set[str] = set()
    include_stack: list[_IncludeStackEntry] = []
    invoc_stack: list[_InvocStackEntry] = []
    active_set: set[str] = set()

    def process(elems_iter: typing.Iterator[_cd.Element], error_occurred: _b.Wrap[bool]) -> _cabc.Iterator[_ct.Token]:
        base_level = len(invoc_stack)
        def next_elem() -> _cd.Element:
            while len(invoc_stack) > base_level:
                entry = invoc_stack[-1]
                if entry.read_pos < len(entry.replacement):
                    token = entry.replacement[entry.read_pos]
                    entry.read_pos += 1
                    return token
                pop_invoc()
            return next(elems_iter)

        tokens:        list[_ct.Token]
        tokens_offset: int
        arg_delims:    list[_ArgDelim]

        def record_arg(closing_token: _ct.Token) -> int:
            begin = tokens_offset
            end   = len(tokens)
            arg_delims.append(_ArgDelim(begin, end, closing_token.pos))
            return end

        def get_arg(begin: int, end: int) -> _cc.MacroArg:
            assert begin <= end <= len(arg_delims)
            assert end > 0
            closing_delim = arg_delims[end - 1]
            if begin < end:
                i = arg_delims[begin].begin
                j = closing_delim.end
                while i < j and tokens[i].type_ in _ct.SPACE:
                    i += 1
                while i < j and tokens[j - 1].type_ in _ct.SPACE:
                    j -= 1
                arg_tokens = tokens[i:j]
            else:
                arg_tokens = []
            return _cc.MacroArg(arg_tokens, closing_delim.pos)

        elem = next_elem()
        while True:
            if not isinstance(elem, _ct.Token):
                assert isinstance(elem, _cd.UnparsedDirective)
                assert not invoc_stack
                direc = elem
                directive_handler(direc.tokens, direc.pos, direc.end_pos, direc.end_of_input)
                elem = next_elem()
                continue
            token = elem
            if token.type_ is not _ct.TokenType.IDENTIFIER:
                yield token
                if token.type_ is not _ct.TokenType.END_OF_INPUT:
                    elem = next_elem()
                    continue
                break
            name = token.text
            macro = macro_registry.get(name)
            if macro is None:
                yield token
                elem = next_elem()
                continue
            if name in active_set:
                yield dataclasses.replace(token, type_=_ct.TokenType.BLOCKED_IDENTIFIER)
                elem = next_elem()
                continue
            invoc_pos = token.pos
            signature = macro.signature
            if signature.params is None:
                # Object-like macro
                match macro:
                    case _cc.PredefinedMacro():
                        replacement = macro.func(invoc_pos, arguments=None, va_args=None)
                    case _RegularMacro():
                        replacement = expand_replacement(invoc_pos, macro.definition_pos, signature, macro.replacement,
                                                         arguments=None, va_args=None)
                    case _:
                        typing.assert_never(macro)
                if replacement is not None:
                    push_invoc(name, replacement, invoc_pos)
                else:
                    error_occurred.value = True
                elem = next_elem()
                continue

            # Look ahead for opening parenthesis
            tokens = [token]
            found_lparen = False
            pos: _ct.Position | None = None
            while True:
                elem = next_elem()
                if not isinstance(elem, _ct.Token):
                    assert isinstance(elem, _cd.UnparsedDirective)
                    direc = elem
                    pos = direc.pos
                    break
                token = elem
                if token.type_ is _ct.TokenType.LPAREN:
                    found_lparen = True
                    break
                if token.type_ in _ct.SPACE:
                    tokens.append(token)
                    continue
                pos = token.pos
                break
            if not found_lparen:
                if isinstance(macro, _cc.PredefinedMacro) and macro.require_paren:
                    assert pos is not None
                    error(pos, "Expected opening parenthesis after `%s`", name)
                    error_occurred.value = True
                yield from tokens
                continue

            # Function-like macro
            tokens = []
            tokens_offset = 0
            arg_delims = []
            paren_level = 1
            while True:
                elem = next_elem()
                if not isinstance(elem, _ct.Token):
                    assert isinstance(elem, _cd.UnparsedDirective)
                    direc = elem
                    error(direc.pos, "Preprocessing directive inside macro argument is not allowed")
                    continue
                token = elem
                if token.type_ is _ct.TokenType.IDENTIFIER:
                    if token.text in active_set:
                        token = dataclasses.replace(token, type_=_ct.TokenType.BLOCKED_IDENTIFIER)
                elif token.type_ is _ct.TokenType.COMMA:
                    if paren_level == 1:
                        tokens_offset = record_arg(token) + 1
                elif token.type_ is _ct.TokenType.LPAREN:
                    paren_level += 1
                elif token.type_ is _ct.TokenType.RPAREN:
                    paren_level -= 1
                    if paren_level == 0:
                        record_arg(token)
                        break
                elif token.type_ is _ct.TokenType.END_OF_INPUT or token.type_ is _ct.TokenType.END_OF_INCLUDE:
                    error(token.pos, "Expected closing parenthesis or comma in invocation of function-like macro %s",
                          _b.clamped_quote(name, 64))
                    error_occurred.value = True
                    break
                tokens.append(token)
                continue
            if paren_level > 0:
                continue

            n = len(signature.params)
            if len(arg_delims) < n:
                pos = arg_delims[-1].pos
                error(pos, "Too few arguments in invocation of function-like macro %s", _b.clamped_quote(name, 64))
                error_occurred.value = True
                elem = next_elem()
                continue
            is_variadic = signature.params is not None and signature.is_variadic
            if not is_variadic and len(arg_delims) > n and (len(arg_delims) > 1 or get_arg(0, 1).tokens):
                # Determine the position of the delimiter (comma or closing parenthesis)
                # that succeeds the last argument with a corresponding parameter, or, if
                # there are no parameters, the position of the first non-whitespace token of
                # the first argument, or, if the first argument is empty, the position of
                # the closing parenthesis.
                if n > 0:
                    pos = arg_delims[n - 1].pos
                else:
                    arg = get_arg(0, 1)
                    pos = arg.tokens[0].pos if arg.tokens else arg.end_pos
                error(pos, "Too many arguments in invocation of function-like macro %s", _b.clamped_quote(name, 64))
                error_occurred.value = True
                elem = next_elem()
                continue

            arguments = [get_arg(i, i + 1) for i in range(n)]
            va_args = None
            if is_variadic:
                va_args = get_arg(n, len(arg_delims))
            match macro:
                case _cc.PredefinedMacro():
                    replacement = macro.func(invoc_pos, arguments, va_args)
                case _RegularMacro():
                    replacement = expand_replacement(invoc_pos, macro.definition_pos, signature, macro.replacement,
                                                     arguments, va_args)
                case _:
                    typing.assert_never(macro)
            if replacement is not None:
                push_invoc(name, replacement, invoc_pos)
            else:
                error_occurred.value = True
            elem = next_elem()

    def push_invoc(macro_name: str, replacement: list[_ct.Token], invoc_pos: _ct.Position) -> None:
        assert macro_name not in active_set
        active_set.add(macro_name)
        entry = _InvocStackEntry(invoc_pos, macro_name, replacement)
        invoc_stack.append(entry)

    def pop_invoc() -> None:
        entry = invoc_stack.pop()
        active_set.remove(entry.macro_name)

    def expand_replacement(invoc_pos: _ct.Position, def_pos: _ct.Position, signature: _cd.MacroSignature,
                           replacement: tuple[_cd.ReplaceElem, ...], arguments: list[_cc.MacroArg] | None,
                           va_args: _cc.MacroArg | None) -> list[_ct.Token] | None:
        assert (signature.params is not None) == (arguments is not None)
        assert (signature.params is not None and signature.is_variadic) == (va_args is not None)

        invoc_context = _ct.InvocContext(def_pos.context.file_index, invoc_pos)

        def expand(elements: _cabc.Sequence[_cd.ReplaceElem]) -> list[_ct.Token]:
            result: list[_ct.Token] = []
            for elem in elements:
                if not isinstance(elem, _cd.FuseOperation):
                    result += expand_primitive(elem, is_fuse_context=False)
                    continue
                fuse_operation = elem
                accum: _ct.Token | None
                composed: bool
                def add(token: _ct.Token, operator_pos: _ct.Position) -> None:
                    nonlocal accum, composed
                    if accum is None:
                        assert not composed
                        accum = token
                        return
                    # Keep position of first operator that performs a nontrivial fusing operation
                    fuse_pos = accum.pos if composed else operator_pos.with_context(invoc_context)
                    accum = fuse_tokens(accum, token, fuse_pos)
                    composed = True
                assert fuse_operation.rights
                accum = None
                if tokens := expand_primitive(fuse_operation.left, is_fuse_context=True):
                    result += tokens[:-1]
                    token = tokens[-1]
                    assert token.type_ not in _ct.SPACE
                    accum = token
                composed = False
                for right in fuse_operation.rights[:-1]:
                    tokens = expand_primitive(right.operand, is_fuse_context=True)
                    n = len(tokens)
                    if n == 0:
                        continue
                    token = tokens[0]
                    assert token.type_ not in _ct.SPACE
                    add(token, right.pos)
                    if n == 1:
                        continue
                    if accum is not None:
                        result.append(accum)
                    result += tokens[1:-1]
                    token = tokens[-1]
                    assert token.type_ not in _ct.SPACE
                    accum = token
                    composed = False
                    continue
                last_right = fuse_operation.rights[-1]
                tokens = expand_primitive(last_right.operand, is_fuse_context=True)
                n = len(tokens)
                if n > 0:
                    add(tokens[0], last_right.pos)
                if accum is not None:
                    result.append(accum)
                result += tokens[1:]
            return result

        def expand_primitive(prim: _cd.ReplacePrim, is_fuse_context: bool) -> _cabc.Sequence[_ct.Token]:
            match prim:
                case _ct.Token() as token:
                    return [dataclasses.replace(token, pos=token.pos.with_context(invoc_context))]
                case _cd.ParamRef() as ref:
                    return expand_arg(ref.param_index, is_fuse_context)
                case _cd.VaArgs():
                    return expand_arg(None, is_fuse_context)
                case _cd.VaOpt() as va_opt:
                    return expand_va_opt(va_opt, trim=is_fuse_context)
                case _cd.StringifyOperation() as op:
                    match op.operand:
                        case _cd.ParamRef() as ref:
                            return [stringify_arg(ref.param_index, op.pos)]
                        case _cd.VaArgs():
                            return [stringify_arg(None, op.pos)]
                        case _cd.VaOpt() as va_opt:
                            tokens = expand_va_opt(va_opt, trim=True)
                            return [stringify(tokens, op.pos.with_context(invoc_context))]
                    typing.assert_never(op.operand)
            typing.assert_never(prim)

        def expand_va_opt(va_opt: _cd.VaOpt, trim: bool) -> list[_ct.Token]:
            expanded = expand_arg(None, is_fuse_context=False)
            if all(t.type_ in _ct.SPACE for t in expanded):
                return []
            tokens = expand(va_opt.elements)
            if not trim:
                return tokens
            i = 0
            j = len(tokens)
            while i < j and tokens[i].type_ in _ct.SPACE:
                i += 1
            while i < j and tokens[j - 1].type_ in _ct.SPACE:
                j -= 1
            return tokens[i:j]

        def expand_arg(param_index: int | None, is_fuse_context: bool) -> _cabc.Sequence[_ct.Token]:
            slot = get_arg_slot(param_index)
            arg = slot.arg
            if is_fuse_context:
                return arg.tokens
            if slot.expanded is None:
                result = macro_expand(arg.tokens, arg.end_pos)
                if result is None:
                    raise _ExpandError
                slot.expanded = result
            return slot.expanded

        def stringify_arg(param_index: int | None, operator_pos: _ct.Position) -> _ct.Token:
            slot = get_arg_slot(param_index)
            pos = operator_pos.with_context(invoc_context)
            if slot.stringified is not None:
                return dataclasses.replace(slot.stringified, pos=pos)
            token = stringify(slot.arg.tokens, pos)
            slot.stringified = token
            return token

        arg_slots = [_ArgSlot(a) for a in arguments] if arguments is not None else None
        va_args_slot = None
        if va_args is not None:
            va_args_slot = _ArgSlot(va_args)

        def get_arg_slot(index: int | None) -> _ArgSlot:
            if index is None:
                assert va_args_slot is not None
                return va_args_slot
            assert arg_slots
            return arg_slots[index]

        try:
            return expand(replacement)
        except _ExpandError:
            return None

    def macro_expand(tokens: _cabc.Sequence[_ct.Token], end_pos: _ct.Position) -> list[_ct.Token] | None:
        tokens_2 = list(tokens) + [_ct.Token(_ct.TokenType.END_OF_INPUT, "", end_pos)]
        result: list[_ct.Token] = []
        error_occurred = _b.Wrap(False)
        for token in process(iter(tokens_2), error_occurred):
            if token.type_ is _ct.TokenType.END_OF_INPUT:
                break
            result.append(token)
        if error_occurred.value:
            return None
        return result

    # Passed token sequence must have no leading or trailing whitespace: C++26 requires that
    # the stringification operation removes leading and trailing whitespace. In every case
    # other than `#__VA_OPT(...)`, there is nothing to do, because regular arguments,
    # including `__VA_ARGS__`, have already been stripped of leading and trailing
    # whitespace. The solution is therefore to specifically remove leading and trailing
    # whitespace when performing stringification in the context of
    # `__VA_OPT__()`. Therefore, the caller must ensure absence of leading and trailing
    # whitespace.
    #
    def stringify(tokens: list[_ct.Token], operator_pos: _ct.Position) -> _ct.Token:
        parts: list[str] = []
        pending_space = False
        def flush_space() -> None:
            nonlocal pending_space
            if pending_space:
                parts.append(" ")
                pending_space = False
        token: _ct.Token | None
        for token in tokens:
            if token.type_ in _ct.SPACE:
                pending_space = True
                continue
            flush_space()
            part = token.reconstruct()
            # C++26 mandates that escaping only takes place on string and character literals
            if token.type_ in {_ct.TokenType.RAW_STRING_LIT, _ct.TokenType.STRING_LIT, _ct.TokenType.CHAR_LIT}:
                part = part.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
            parts.append(part)
        flush_space()
        text = '"%s"' % "".join(parts)
        token = synthesize_token(text, operator_pos)
        if token is None:
            error(operator_pos, "Stringification did not produce a valid preprocessing token")
            raise _ExpandError
        assert token.type_ is _ct.TokenType.STRING_LIT
        return token

    def fuse_tokens(left: _ct.Token, right: _ct.Token, operator_pos: _ct.Position) -> _ct.Token:
        text = left.reconstruct() + right.reconstruct()
        token = synthesize_token(text, operator_pos)
        if token is None:
            error(operator_pos, "Fusion %s is not a valid preprocessing token" % _b.clamped_quote(text, 64))
            raise _ExpandError
        if token.type_ is _ct.TokenType.IDENTIFIER:
            if not _cd.verify_no_va_names(token.text, operator_pos, error, synthetic=True):
                raise _ExpandError
        return token

    def synthesize_token(text: str, pos: _ct.Position) -> _ct.Token | None:
        tokens = synthesize_tokens(text, pos)
        return tokens[0] if tokens is not None and len(tokens) == 1 else None

    def synthesize_tokens(text: str, pos: _ct.Position, offset_map: _tp.PosMap | None = None,
                          generate_error_messages: bool = False) -> list[_ct.Token] | None:
        dummy_context = _ct.RootContext(file_index=0)
        dummy_tracker = _tp.TextPosTracker()
        with io.StringIO(text) as input_:
            has_error = False
            def error_handler(subpos: _ct.Position, message: str, *args: typing.Any) -> None:
                nonlocal has_error
                if generate_error_messages:
                    pos_2 = get_pos(subpos.pos_in_file)
                    error(pos_2, message, *args)
                has_error = True
            def get_pos(offset: int) -> _ct.Position:
                if offset_map is None:
                    return pos
                offset_2 = offset_map.map_(offset)
                return pos.shift(offset_2)
            tokenizer = _ct.Tokenizer(input_, dummy_context, dummy_tracker, error_handler)
            tokens: list[_ct.Token] = []
            while True:
                token = tokenizer.next_token()
                if token.type_ is _ct.TokenType.END_OF_INPUT:
                    return tokens if not has_error else None
                pos_2 = get_pos(token.pos.pos_in_file)
                token_2 = dataclasses.replace(token, pos=pos_2, synthetic=True)
                tokens.append(token_2)

    def directive_handler(tokens: _cabc.Sequence[_ct.Token], pos: _ct.Position, end_pos: _ct.Position,
                          end_of_input: bool) -> None:
        result = _cd.preparse_directive(tokens, error)
        if result is None:
            return
        directive_type, remaining_tokens = result
        macro: _Macro | None
        match directive_type:
            case _cd.DirectiveType.NULL:
                return
            case _cd.DirectiveType.IF:
                raise NotImplementedError         
            case _cd.DirectiveType.IFDEF:
                raise NotImplementedError         
            case _cd.DirectiveType.IFNDEF:
                raise NotImplementedError         
            case _cd.DirectiveType.ELIF:
                raise NotImplementedError         
            case _cd.DirectiveType.ELIFDEF:
                raise NotImplementedError         
            case _cd.DirectiveType.ELIFNDEF:
                raise NotImplementedError         
            case _cd.DirectiveType.ELSE:
                raise NotImplementedError         
            case _cd.DirectiveType.ENDIF:
                raise NotImplementedError         
            case _cd.DirectiveType.INCLUDE:
                include_directive = _cd.parse_include_directive(remaining_tokens, pos, end_pos, macro_expand, error)
                if include_directive is None:
                    return
                includer_index = include_stack[-1].file_index if include_stack else root_file_index
                file_index = app.resolve_include(include_directive.path, include_directive.resolution_type,
                                                 includer_index)
                if file_index is None:
                    match include_directive.resolution_type:
                        case _cd.ResolutionType.BRACKETED:
                            error(pos, "Cannot find header <%s>", include_directive.path)
                            return
                        case _cd.ResolutionType.QUOTED:
                            error(pos, 'Cannot find source file "%s"', include_directive.path)
                            return
                    typing.assert_never(include_directive.resolution_type)
                source = app.open_file(file_index)
                context = _ct.IncludeContext(file_index, include_directive.pos)
                text_pos_tracker = source.position_tracker.text_pos_tracker
                # If the include directive is terminated by a newline token, the last line
                # of the included file should also be terminated by a newline token
                ensure_final_newline = not end_of_input
                tokenizer = _ct.Tokenizer(source.input_, context, text_pos_tracker, error,
                                          ensure_final_newline=ensure_final_newline)
                directive_separator = _cd.DirectiveSeparator(tokenizer)
                entry = _IncludeStackEntry(file_index, source, directive_separator)
                include_stack.append(entry)
                return
            case _cd.DirectiveType.DEFINE:
                define_directive = _cd.parse_define_directive(remaining_tokens, pos, end_pos, error)
                if define_directive is None:
                    return
                signature = define_directive.signature
                name = signature.name
                if name in builtin_macros:
                    error(pos, "Cannot define built-in macro `%s`", name)
                    return
                existing = macro_registry.get(name)
                if existing:
                    # Identical redefinition is a no-op
                    same = (isinstance(existing, _RegularMacro) and
                            _same_macro_signature(existing.signature, signature) and
                            _same_replacement_list(existing.replacement, define_directive.replacement))
                    if same:
                        return
                    error(pos, "Redefinition of macro %s", _b.clamped_quote(name, 64))
                    # FIXME: Consider logging separate message ("note" level) pointing to
                    # position of preexisting definition    
                    return
                macro = _RegularMacro(signature, define_directive.replacement, define_directive.pos)
                macro_registry[name] = macro
                return
            case _cd.DirectiveType.UNDEF:
                undef_directive = _cd.parse_undef_directive(remaining_tokens, pos, end_pos, error)
                if undef_directive is None:
                    return
                if undef_directive.name in builtin_macros:
                    error(pos, "Cannot undefine built-in macro `%s`", undef_directive.name)
                    return
                macro = macro_registry.get(undef_directive.name)
                if macro is None:
                    return  # No-op
                del macro_registry[undef_directive.name]
                return
            case _cd.DirectiveType.LINE:
                line_directive = _cd.parse_line_directive(remaining_tokens, pos, end_pos, macro_expand,
                                                          config.encoding_info, error)
                if line_directive is None:
                    return
                # A `#line` directive applies to the first physical line that follows the
                # last physical line of the directive. Therefore, if the directive is
                # terminated by the end of input, there is nothing for it to apply to. Had
                # the directive been terminated by a newline token that was the last token
                # in the file, the directive would still have applied to the "end of input"
                # token.
                if end_of_input:
                    return
                # Since the directive is terminated by a newline token, the current line
                # index of the position tracker is the index of the first physical line that
                # follows the directive, which is the target line index of the directive
                # (guaranteed by the directive separator).
                if include_stack:
                    top = include_stack[-1]
                    assert end_pos.context.file_index == top.file_index
                    source = top.source
                else:
                    assert end_pos.context.file_index == root_file_index
                    source = root_source
                line_index_base = source.position_tracker.current_line_index
                line_no_base = line_directive.line_no
                source.position_tracker.add_override(line_directive.path, line_index_base, line_no_base)
                return
            case _cd.DirectiveType.ERROR:
                text = "".join(token.reconstruct() for token in remaining_tokens)
                app.handle_message(MessageType.ERROR, pos, "#error %s", text)
                return
            case _cd.DirectiveType.WARNING:
                text = "".join(token.reconstruct() for token in remaining_tokens)
                app.handle_message(MessageType.WARNING, pos, "#warning %s", text)
                return
            case _cd.DirectiveType.PRAGMA:
                app.handle_pragma(remaining_tokens, pos, end_pos)
                return
        typing.assert_never(directive_type)

    def error(pos: _ct.Position, message: str, *args: typing.Any) -> None:
        app.handle_message(MessageType.ERROR, pos, message, *args)

    class ObjectlikeFunction(typing.Protocol):
        def __call__(self, invoc_pos: _ct.Position) -> list[_ct.Token] | None:
            ...

    class FunctionlikeFunction(typing.Protocol):
        def __call__(self, invoc_pos: _ct.Position, arg: _cc.MacroArg) -> list[_ct.Token] | None:
            ...

    def add_objectlike_macro(name: str, func: ObjectlikeFunction | None) -> None:
        if func is not None:
            signature = _cd.MacroSignature(name, params=None, is_variadic=False)
            require_paren = False
            def func_2(invoc_pos: _ct.Position, arguments: list[_cc.MacroArg] | None,
                       va_args: _cc.MacroArg | None) -> list[_ct.Token] | None:
                return func(invoc_pos)
            macro_registry[name] = _cc.PredefinedMacro(signature, require_paren, func_2)
        builtin_macros.add(name)

    def add_functionlike_macro(name: str, func: FunctionlikeFunction | None) -> None:
        if func is not None:
            signature = _cd.MacroSignature(name, params=("_",), is_variadic=False)
            require_paren = True
            def func_2(invoc_pos: _ct.Position, arguments: list[_cc.MacroArg] | None,
                       va_args: _cc.MacroArg | None) -> list[_ct.Token] | None:
                assert arguments is not None
                return func(invoc_pos, arguments[0])
            macro_registry[name] = _cc.PredefinedMacro(signature, require_paren, func_2)
        builtin_macros.add(name)

    def date_func(invoc_pos: _ct.Position) -> list[_ct.Token] | None:
        months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
        text = '"%s %2d %04d"' % (months[date.month - 1], date.day, date.year)
        token = _ct.Token(_ct.TokenType.STRING_LIT, text, invoc_pos, synthetic=True)
        return [token]

    def time_func(invoc_pos: _ct.Position) -> list[_ct.Token] | None:
        text = date.strftime('"%H:%M:%S"')
        token = _ct.Token(_ct.TokenType.STRING_LIT, text, invoc_pos, synthetic=True)
        return [token]

    def file_func(invoc_pos: _ct.Position) -> list[_ct.Token] | None:
        resolved_position = resolve_root_invoc_pos(invoc_pos)
        text = _make_string_lit(resolved_position.path)
        token = _ct.Token(_ct.TokenType.STRING_LIT, text, invoc_pos, synthetic=True)
        return [token]

    def line_func(invoc_pos: _ct.Position) -> list[_ct.Token] | None:
        resolved_position = resolve_root_invoc_pos(invoc_pos)
        text = str(resolved_position.line_no)
        token = _ct.Token(_ct.TokenType.NUMBER, text, invoc_pos, synthetic=True)
        return [token]

    def resolve_root_invoc_pos(invoc_pos: _ct.Position) -> ResolvedPosition:
        pos = invoc_pos
        while isinstance(pos.context, _ct.InvocContext):
            pos = pos.context.invoc_pos
        if include_stack:
            top = include_stack[-1]
            assert pos.context.file_index == top.file_index
            source = top.source
        else:
            assert pos.context.file_index == root_file_index
            source = root_source
        return source.position_tracker(pos.pos_in_file)

    def pragma_func(invoc_pos: _ct.Position, arg: _cc.MacroArg) -> list[_ct.Token] | None:
        expanded = macro_expand(arg.tokens, arg.end_pos)
        if expanded is None:
            return None
        i = 0
        j = len(expanded)
        while i < j and expanded[i].type_ in _ct.SPACE:
            i += 1
        while i < j and expanded[j - 1].type_ in _ct.SPACE:
            j -= 1
        if j - i != 1 or expanded[i].type_ is not _ct.TokenType.STRING_LIT:
            pos = expanded[i].pos if i < j else arg.end_pos
            error(pos, "Invalid argument in _Pragma() invocation: Must be a single string literal")
            return None
        token = expanded[i]
        text = token.text
        # Since a string literal cannot have resolved UCNs before the closing quotation
        # mark, `text` and `token.reconstruct()` are equal at least up until the closing
        # quotation mark
        i = text.find('"')
        j = text.rfind('"')
        assert 0 <= i < j
        if j + 1 != len(text):
            pos = token.subpos(j + 1)
            error(pos, "Invalid argument in _Pragma() invocation: String literal must have no suffix")
            return None
        i += 1
        builder = _tp.PosMappedStringBuilder()
        builder.bump_ref_pos_to(i)
        while True:
            k = text.find("\\", i, j)
            if k < 0:
                builder.add_linear(text[i:j])
                break
            assert k + 1 < j  # Stray trailing backslash is not possible
            ch = text[k + 1]
            if ch not in '\\"':
                k += 2
                builder.add_linear(text[i:k])
                i = k
                continue
            builder.add_linear(text[i:k])
            builder.add_nonlinear(ch)
            builder.bump_ref_pos_by(2)
            i = k + 2
        pos_mapped_string = builder.finalize_and_get()
        offset_map = pos_mapped_string.pos_map if not token.synthetic else None
        tokens = synthesize_tokens(pos_mapped_string.string, token.pos, offset_map, generate_error_messages=True)
        if tokens is None:
            return None
        end_pos = token.subpos(j)
        i = 0
        j = len(tokens)
        while i < j and tokens[i].type_ in _ct.SPACE:
            i += 1
        while i < j and tokens[j - 1].type_ in _ct.SPACE:
            j -= 1
        app.handle_pragma(tokens[i:j], invoc_pos, end_pos)
        return []

    def make_number_func(text: str) -> ObjectlikeFunction:
        def func(invoc_pos: _ct.Position) -> list[_ct.Token] | None:
            token = _ct.Token(_ct.TokenType.NUMBER, text, invoc_pos, synthetic=True)
            return [token]
        return func

    add_objectlike_macro("__cplusplus", make_number_func("%sL" % config.cplusplus))
    add_objectlike_macro("__DATE__", date_func)
    add_objectlike_macro("__TIME__", time_func)
    add_objectlike_macro("__FILE__", file_func)
    add_objectlike_macro("__LINE__", line_func)
    add_objectlike_macro("__STDC__", make_number_func("1" if config.stdc else "0")
                         if config.stdc is not None else None)
    add_objectlike_macro("__STDC_EMBED_NOT_FOUND__", make_number_func("0"))
    add_objectlike_macro("__STDC_EMBED_FOUND__", make_number_func("1"))
    add_objectlike_macro("__STDC_EMBED_EMPTY__", make_number_func("2"))
    add_objectlike_macro("__STDC_HOSTED__", make_number_func("1" if config.stdc_hosted else "0"))
    add_objectlike_macro("__STDC_VERSION__", None)
    add_objectlike_macro("__STDC_MB_MIGHT_NEQ_WC__", make_number_func("1") if config.stdc_mb_might_neq_wc else None)
    add_objectlike_macro("__STDC_ISO_10646__", make_number_func("%sL" % config.stdc_iso_10646)
                         if config.stdc_iso_10646 is not None else None)
    add_objectlike_macro("__STDCPP_DEFAULT_NEW_ALIGNMENT__",
                         make_number_func("%suz" % config.stdcpp_default_new_alignment))
    add_objectlike_macro("__STDCPP_THREADS__", make_number_func("1") if config.stdcpp_threads else None)
    add_objectlike_macro("__STDCPP_FLOAT16_T__", make_number_func("1") if config.stdcpp_float16_t else None)
    add_objectlike_macro("__STDCPP_FLOAT32_T__", make_number_func("1") if config.stdcpp_float32_t else None)
    add_objectlike_macro("__STDCPP_FLOAT64_T__", make_number_func("1") if config.stdcpp_float64_t else None)
    add_objectlike_macro("__STDCPP_FLOAT128_T__", make_number_func("1") if config.stdcpp_float128_t else None)
    add_objectlike_macro("__STDCPP_BFLOAT16_T__", make_number_func("1") if config.stdcpp_bfloat16_t else None)
    add_functionlike_macro("_Pragma", pragma_func)

    for name in _cc.FEATURE_TEST_MACROS:
        value = config.feature_test_macros.get(name)
        add_objectlike_macro(name, make_number_func("%sL" % value) if value is not None else None)

    # FIXME: Support special built-in macros `__has_embed`, `__has_include`, and
    # `__has_cpp_attribute`        

    if config.predefined_macros is not None:
        for macro in config.predefined_macros:
            macro_registry[macro.signature.name] = macro

    text_pos_tracker = root_source.position_tracker.text_pos_tracker
    root_context = _ct.RootContext(root_file_index)
    tokenizer = _ct.Tokenizer(root_source.input_, root_context, text_pos_tracker, error)
    directive_separator = _cd.DirectiveSeparator(tokenizer)
    iterator = _ElementIterator(directive_separator, include_stack, error)
    error_occurred = _b.Wrap(False)
    try:
        for token in process(iterator, error_occurred):
            if token.type_ is _ct.TokenType.BLOCKED_IDENTIFIER:
                yield dataclasses.replace(token, type_=_ct.TokenType.IDENTIFIER)
                continue
            if token.type_ is _ct.TokenType.END_OF_INCLUDE:
                continue
            yield token
    finally:
        for entry in include_stack:
            entry.source.input_.close()


type _Macro = _cc.PredefinedMacro | _RegularMacro

@dataclasses.dataclass(slots=True, frozen=True)
class _RegularMacro(_cc.MacroBase):
    replacement:    tuple[_cd.ReplaceElem, ...]
    definition_pos: _ct.Position


@dataclasses.dataclass(slots=True, frozen=True)
class _IncludeStackEntry:
    file_index:          int
    source:              Source
    directive_separator: _cd.DirectiveSeparator


@dataclasses.dataclass(slots=True)
class _InvocStackEntry:
    invoc_pos:   _ct.Position
    macro_name:  str
    replacement: list[_ct.Token]
    read_pos:    int = 0


@dataclasses.dataclass(slots=True, frozen=True)
class _ArgDelim:
    begin: int
    end:   int
    pos:   _ct.Position  # Position of comma or closing parenthesis


@dataclasses.dataclass(slots=True)
class _ArgSlot:
    arg:         _cc.MacroArg
    expanded:    list[_ct.Token] | None = None
    stringified: _ct.Token | None       = None


class _ExpandError(Exception):
    pass


class _ElementIterator(_cabc.Iterator[_cd.Element]):
    def __init__(self, root_directive_separator: _cd.DirectiveSeparator, include_stack: list[_IncludeStackEntry],
                 error_handler: _ct.ErrorHandler) -> None:
        self._root_directive_separator = root_directive_separator
        self._include_stack = include_stack
        self._error_handler = error_handler
        self._at_end = False

    @typing.override
    def __next__(self) -> _cd.Element:
        token: _ct.Token | None
        while True:
            if not self._include_stack:
                if self._at_end:
                    raise StopIteration
                elem = self._root_directive_separator.next_elem()
                if not isinstance(elem, _ct.Token):
                    return elem
                token = elem
                break
            top = self._include_stack[-1]
            elem = top.directive_separator.next_elem()
            if not isinstance(elem, _ct.Token):
                return elem
            token = elem
            if token.type_ is not _ct.TokenType.END_OF_INPUT:
                break
            top.source.input_.close()
            self._include_stack.pop()
            return _ct.Token(_ct.TokenType.END_OF_INCLUDE, "", token.pos)
        token_type = token.type_
        if token_type is _ct.TokenType.IDENTIFIER:
            if not _cd.verify_no_va_names(token.text, token.pos, self._error_handler, synthetic=False):
                token = dataclasses.replace(token, type_=_ct.TokenType.BAD_IDENTIFIER)
        elif token_type is _ct.TokenType.END_OF_INPUT:
            self._at_end = True
        return token


def _make_string_lit(string: str) -> str:
    parts: list[str] = []
    for ch in string:
        result = _SIMPLE_ESCAPES.get(ch)
        if result is not None:
            part = result
        elif ch.isprintable():
            part = ch
        else:
            code_point = ord(ch)
            if 0xD800 <= code_point <= 0xDFFF:
                code_point = 0xFFFD  # Unicode replacement character
            if code_point <= 0xFFFF:
                part = "\\u%04X" % code_point
            else:
                part = "\\U%08X" % code_point
        parts.append(part)
    return '"%s"' % "".join(parts)


_SIMPLE_ESCAPES = {
    '\\': '\\\\',
    '"':  '\\"',
    '\a': '\\a',
    '\b': '\\b',
    '\f': '\\f',
    '\n': '\\n',
    '\r': '\\r',
    '\t': '\\t',
    '\v': '\\v',
}


def _same_macro_signature(a: _cd.MacroSignature, b: _cd.MacroSignature) -> bool:
    return (a.name == b.name and
            a.params == b.params and
            (a.params is None or a.is_variadic == b.is_variadic))

def _same_replacement_list(a: _cabc.Sequence[_cd.ReplaceElem], b: _cabc.Sequence[_cd.ReplaceElem]) -> bool:
    def same_seq(a: _cabc.Sequence[_cd.ReplaceElem], b: _cabc.Sequence[_cd.ReplaceElem]) -> bool:
        i = 0
        j = 0
        m = len(a)
        n = len(b)
        while i < m and j < n:
            e = a[i]
            f = b[j]
            i += 1
            j += 1
            # All runs of whitespace need to be considered the same
            s = isinstance(e, _ct.Token) and e.type_ in _ct.SPACE
            t = isinstance(f, _ct.Token) and f.type_ in _ct.SPACE
            if s or t:
                if not (s and t):
                    return False
                while i < m:
                    match a[i]:
                        case _ct.Token() as token:
                            if token.type_ in _ct.SPACE:
                                i += 1
                                continue
                    break
                while j < n:
                    match b[j]:
                        case _ct.Token() as token:
                            if token.type_ in _ct.SPACE:
                                j += 1
                                continue
                    break
                continue
            if not same_elem(e, f):
                return False
        return i == m and j == n

    def same_elem(a: _cd.ReplaceElem, b: _cd.ReplaceElem) -> bool:
        match a:
            case _ct.Token():
                return isinstance(b, _ct.Token) and a.type_ is b.type_ and a.text == b.text
            case _cd.ParamRef():
                return isinstance(b, _cd.ParamRef) and a.param_index == b.param_index
            case _cd.VaArgs():
                return isinstance(b, _cd.VaArgs)
            case _cd.VaOpt():
                return isinstance(b, _cd.VaOpt) and same_seq(a.elements, b.elements)
            case _cd.StringifyOperation():
                return isinstance(b, _cd.StringifyOperation) and same_elem(a.operand, b.operand)
            case _cd.FuseOperation():
                if not isinstance(b, _cd.FuseOperation):
                    return False
                if not same_elem(a.left, b.left):
                    return False
                if len(a.rights) != len(b.rights):
                    return False
                for r, s in zip(a.rights, b.rights):
                    if not same_elem(r.operand, s.operand):
                        return False
                return True
            case _:
                typing.assert_never(a)

    return same_seq(a, b)
