# =================================================================
#
# Authors: Seth Girvin, Erez Shinan
#
# Copyright (c) 2020 Seth Girvin
#
# Permission is hereby granted, free of charge, to any person
# obtaining a copy of this software and associated documentation
# files (the "Software"), to deal in the Software without
# restriction, including without limitation the rights to use,
# copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the
# Software is furnished to do so, subject to the following
# conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES
# OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
# NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT
# HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY,
# WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
# FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR
# OTHER DEALINGS IN THE SOFTWARE.
#
# =================================================================

from __future__ import annotations
import os
import bisect
import logging
from io import open
from lark import Lark, ParseError, Tree, UnexpectedInput, UnexpectedToken
from typing import Any, IO


log = logging.getLogger("mappyfile")


def string_to_boolean(string_value: str):
    return string_value.lower() not in ("false", "no", "0", "off")


# Uses Hyperlark (https://hyperlark.io/) when it is installed, unless
# MAPPYFILE_USE_HYPERLARK is false. Otherwise, uses Lark, sped up by lark_cython
# when it is installed, unless MAPPYFILE_USE_CYTHON is false.
use_hyperlark = string_to_boolean(os.environ.get("MAPPYFILE_USE_HYPERLARK", "True"))
use_cython = string_to_boolean(os.environ.get("MAPPYFILE_USE_CYTHON", "True"))
hyperlark: Any = None
lark_cython = None

if use_hyperlark:
    try:
        import hyperlark  # type: ignore
        from hyperlark.compat import to_lark_error  # type: ignore
    except ImportError:
        hyperlark = None

if use_cython and not hyperlark:
    try:
        import lark_cython  # type: ignore
    except ImportError:
        pass


class _HyperlarkParser:
    """
    Hyperlark's parser for the Mapfile grammar. It builds lark's Tree and raises
    lark's exception classes, so callers see the same classes as with lark
    """

    def __init__(self, **options):
        self._parser = hyperlark.Lark.open(
            "mapfile.lark", rel_to=__file__, parser="lalr", tree_class=Tree, **options
        )

    def parse(self, text: str) -> Any:
        try:
            return self._parser.parse(text)
        except hyperlark.LarkError as ex:
            raise to_lark_error(ex) from None


class Parser:
    def __init__(
        self,
        expand_includes: bool = True,
        include_comments: bool = False,
        transformer: Any = None,
        **kwargs,
    ):
        """
        transformer: a Lark Transformer applied during the parse, so no parse
        tree is built and parse() returns the transformer's result instead
        """
        if transformer is not None and include_comments:
            raise ValueError(
                "include_comments needs the parse tree, so it cannot be used with a transformer"
            )
        self.expand_includes = expand_includes
        self.include_comments = include_comments
        self.transformer = transformer
        self._comments: list[Any] = []
        self.lalr = self._create_lalr_parser()
        self.kwargs = kwargs

    def _create_lalr_parser(self) -> Any:
        extra_args: dict[str, Any] = {"transformer": self.transformer}

        if self.include_comments:
            extra_args["propagate_positions"] = True
            callbacks = {
                "COMMENT": self._comments.append,
                "CCOMMENT": self._comments.append,
            }
            extra_args["lexer_callbacks"] = callbacks

        if hyperlark:
            return _HyperlarkParser(**extra_args)

        if lark_cython:
            extra_args["_plugins"] = lark_cython.plugins

        return Lark.open("mapfile.lark", rel_to=__file__, parser="lalr", **extra_args)

    def _get_include_filename(self, line: str) -> str:
        if "#" in line:
            # remove any comments on the same line
            line = line.split("#")[0]

        include_pairs = line.split()
        if len(include_pairs) > 2:
            log.warning(
                "Multiple include files have been found on the same line. "
                "Only the first will be used. "
            )
        inc_file_path = include_pairs[1]

        return inc_file_path.strip("'").strip('"')

    def load_includes(
        self, text: str, fn: str | None = None, _nested_includes: int = 0
    ) -> str:
        # Per default use working directory of the process
        if fn is None:
            fn = os.getcwd() + os.sep

        lines = text.split("\n")
        includes = {}
        for idx, l in enumerate(lines):
            if l.strip().lower().startswith("include"):
                if _nested_includes == 5:
                    raise ValueError("Maximum nested include exceeded! (MaxNested=5)")

                inc_file_path = self._get_include_filename(l)

                if not os.path.isabs(inc_file_path):
                    inc_file_path = os.path.abspath(
                        os.path.join(os.path.dirname(fn), inc_file_path)
                    )
                try:
                    include_text = self.open_file(inc_file_path)
                except IOError as ex:
                    log.warning(
                        "Include file '%s' not found in '%s'", inc_file_path, fn
                    )
                    raise ex
                # recursively load any further includes
                includes[idx] = self.load_includes(
                    include_text, fn=fn, _nested_includes=_nested_includes + 1
                )

        for idx, txt in includes.items():
            lines.pop(idx)  # remove the original include
            lines.insert(idx, txt)
        return "\n".join(lines)

    # the nodes comments are attached to; in METADATA, its string_pairs
    _COMMENT_NODES = frozenset(
        ("composite", "attr", "projection", "string_pair", "config_attr")
    )

    def _assign_comments(self, _tree: Any, text: str) -> None:
        """
        Visit the nodes in Mapfile order: each node that can have comments takes
        the remaining comments up to its first line - for a projection up to its
        END line, so it also takes the comments inside the block
        """
        # A comment immediately after END belongs to the closing composite,
        # not the next attribute or sibling block.
        comments_by_line = {c.line: c for c in self._comments}
        for node in _tree.find_data("composite"):
            meta = node.meta
            comment = comments_by_line.get(meta.end_line)
            if comment is None or comment.start_pos < meta.end_pos:
                continue
            if not text[meta.end_pos : comment.start_pos].strip():
                meta.end_comment = comment.value.strip()
                del comments_by_line[meta.end_line]

        self.comments_dict = {
            line: c.value.strip() for line, c in comments_by_line.items()
        }
        lines = sorted(self.comments_dict)
        i = 0
        for node in _tree.iter_subtrees_topdown():
            if node.data not in self._COMMENT_NODES:
                continue
            if node.data == "projection":
                token = node.children[-1]  # END
            else:
                token = next(node.scan_values(lambda v: v is not None), None)
                if token is None:
                    continue
            j = bisect.bisect_right(lines, token.line, i)
            if j > i:
                comments = [self.comments_dict.pop(line) for line in lines[i:j]]
                node.meta.comments = comments  # type: ignore
                i = j

    def load(self, fp: IO[str]) -> Any:
        text = fp.read()
        if hasattr(fp, "name"):
            fn = (
                fp.name
            )  # name is a read-only attribute and may not be present on all file-like objects.
        else:
            fn = None
        return self.parse(text, fn)

    @staticmethod
    def open_file(fn: str):
        try:
            with open(fn, "r", encoding="utf-8") as f:
                return f.read()
        except UnicodeDecodeError as ex:
            log.debug(ex)
            log.error(
                "Please check the encoding for %s. All Mapfiles should be in utf-8 format.",
                fn,
            )
            raise

    def parse_file(self, fn: str) -> Any:
        text = self.open_file(fn)
        return self.parse(text, fn=fn)

    def parse(self, text: str, fn: str | None = None) -> Any:
        """
        Parse the Mapfile, returning the parse tree - or the transformer's
        result if the Parser was created with one
        """

        if text.strip() == "":
            raise ValueError(f"The file {fn} is empty")

        if self.expand_includes:
            text = self.load_includes(text, fn=fn)

        try:
            self._comments[:] = []  # clear any comments from a previous parse
            tree = self.lalr.parse(text)
            if self.include_comments:
                self._assign_comments(tree, text)

            return tree
        except (ParseError, UnexpectedInput) as ex:
            if isinstance(ex, UnexpectedToken):
                try:
                    ex.accepts  # str(ex) needs this; it fails on lark_cython's parser state
                except AttributeError:
                    ex.interactive_parser = None  # type: ignore[assignment]
            if fn:
                log.error("Parsing of %s unsuccessful", fn)
            else:
                log.error("Parsing of Mapfile unsuccessful")
            log.info(ex)
            raise
