"""Compile and render a presenter template for the compatibility check in a separate, bounded interpreter.

template_service runs this file as a script (`python -I template_check_process.py <memory limit in bytes>`), never imports it.
It reads the template and the sample products as JSON from stdin and writes one result as JSON to stdout.
Only the standard library and Jinja are imported here, so the child neither loads Core nor touches the database.
"""

import json
import resource
import sys
import traceback


def main() -> None:
    memory_limit = int(sys.argv[1])
    # Address space, not RSS: a fresh interpreter with Jinja uses about 40 MB of it, the rest bounds the render.
    try:
        resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))
    except (ValueError, OSError):
        pass  # Unsupported (e.g. macOS): render without a memory limit; the time limit still applies.

    from jinja2 import StrictUndefined, TemplateSyntaxError, UndefinedError
    from jinja2.sandbox import ImmutableSandboxedEnvironment

    request = json.load(sys.stdin)
    env = ImmutableSandboxedEnvironment(
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        newline_sequence="\n",
        undefined=StrictUndefined,
    )
    try:
        template = env.from_string(request["template"])
    except MemoryError:
        raise
    except TemplateSyntaxError:
        result = {"status": "syntax_error", "detail": traceback.format_exc()}
    except Exception:
        result = {"status": "compile_error", "detail": traceback.format_exc()}
    else:
        renders = []
        for sample in request["samples"]:
            try:
                template.render(data=sample)
                renders.append({"status": "ok"})
            except MemoryError:
                # Hitting the memory limit must not look like an ordinary render error.
                raise
            except UndefinedError as exc:
                renders.append({"status": "undefined", "detail": str(exc)})
            except Exception:
                renders.append({"status": "error", "detail": traceback.format_exc()})
        result = {"status": "rendered", "renders": renders}
    json.dump(result, sys.stdout)


if __name__ == "__main__":
    main()
