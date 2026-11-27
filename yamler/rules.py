"""Structural syntax of GitLab 19.5 rules:if, without evaluating variables.

GitLab's lexer knows variables, strings, /patterns/, null, ==, !=, =~, !~,
&&, || and parentheses. It has no negation operator and no true/false literals.
"""
import re


_TOKEN = re.compile(
    r'''(?P<space>\s+)|(?P<open>\()|(?P<close>\))'''
    r'''|(?P<binary>==|!=|=~|!~|&&|\|\|)'''
    r'''|(?P<value>\$\[\[\s*inputs\.[\w-]+\s*\]\]|\$\w+|null\b'''
    r'''|"[^"\n]*"|'[^'\n]*'|/(?:\\.|[^/\\])+/[ismU]*)''',
    re.ASCII,
)


def expression_error(statement):
    """Return the first syntax error; GitLab compiles RE2 patterns on the server."""
    if not isinstance(statement, str):
        return None  # The schema reports invalid types.
    depth = position = 0
    need_value = True
    while position < len(statement):
        match = _TOKEN.match(statement, position)
        if match is None:
            return f'Invalid if expression at character {position + 1}.'
        position = match.end()
        kind = match.lastgroup
        if kind == 'space':
            continue
        if need_value:
            if kind == 'open':
                depth += 1
            elif kind == 'value':
                need_value = False
            else:
                return f'if is missing an operand at character {match.start() + 1}.'
        elif kind == 'binary':
            need_value = True
        elif kind == 'close' and depth:
            depth -= 1
        else:
            return f'Unexpected {match.group()!r} in if at character {match.start() + 1}.'
    if need_value:
        return 'The if expression is missing an operand.'
    if depth:
        return 'The if expression is missing a closing parenthesis.'
    return None
