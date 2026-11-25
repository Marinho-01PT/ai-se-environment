"""Frontend wiring checks and the plan's frontend dependency rule."""

from se_agents.code_agent import CodePlan, wire_frontend
from tests.codegen_fixtures import plan_reply
from tools.frontend_check import frontend_problems, html_interface, js_interface, resolve_url

PAGE = "app/static/index.html"


def files(html: str, **scripts: str) -> dict[str, str]:
    out = {PAGE: html, "app/static/styles.css": "body {}"}
    out.update({f"app/static/js/{name}.js": src for name, src in scripts.items()})
    return out


def test_all_scripts_loaded_is_clean():
    html = ('<html><link rel="stylesheet" href="styles.css">'
            '<script src="js/api.js"></script><script src="/static/js/main.js"></script></html>')
    assert frontend_problems(files(html, api="", main=""), "app") == []


def test_unloaded_missing_and_external_scripts_are_reported():
    html = ('<html><script type="module" src="js/main.js"></script>'
            '<script src="js/gone.js"></script><script src="https://cdn.x/lib.js"></script></html>')
    problems = frontend_problems(files(html, main="", page="class Page {}"), "app")
    assert "app/static/js/page.js is not loaded by any HTML page (add a <script src> tag)" in problems
    assert any("gone.js" in p and "missing file" in p for p in problems)
    assert any("external script" in p for p in problems)


def test_es_module_imports_count_as_loaded():
    html = '<html><script type="module" src="js/main.js"></script></html>'
    main = "import { Page } from './page.js';\nnew Page();\n"
    assert frontend_problems(files(html, main=main, page="export class Page {}"), "app") == []


def test_resolve_url_maps_root_relative_to_static():
    assert resolve_url(PAGE, "/js/a.js", "app/static") == "app/static/js/a.js"
    assert resolve_url(PAGE, "../x.js", "app/static") == "app/x.js"


def test_js_interface_lists_classes_methods_and_globals():
    src = """(function (root) {
  class ApiClient {
    constructor(baseUrl) {
      this.baseUrl = baseUrl;
    }
    async getEvents(start, end) {
      if (start) {
        return [];
      }
    }
  }
  root.ApiClient = ApiClient;
})(window);
"""
    out = js_interface(src)
    assert "class ApiClient" in out and "async getEvents(start, end)" in out
    assert "root.ApiClient = ApiClient;" in out and "if (start)" not in out


def test_wire_frontend_generates_pages_first_and_scripts_against_them():
    raw = plan_reply()
    raw["files"][5]["depends_on"] = ["todo_app/static/app.js"]          # page -> script
    raw["files"].append({"path": "todo_app/static/app.js", "purpose": "UI.", "classes": [],
                         "req_ids": [], "depends_on": []})
    plan = wire_frontend(CodePlan.model_validate(raw))
    assert plan.file("todo_app/static/index.html").depends_on == []
    assert plan.file("todo_app/static/app.js").depends_on == ["todo_app/static/index.html"]
    order = [f.path for f in plan.order()]
    assert order.index("todo_app/static/index.html") < order.index("todo_app/static/app.js")


def test_html_interface_lists_ids_and_scripts():
    html = ('<html><button type="button" id="new-event" class="primary">New</button>'
            '<dialog id="event-dialog"></dialog><script src="js/app.js"></script></html>')
    out = html_interface(html)
    assert '<button id="new-event" type="button" class="primary">' in out
    assert '<dialog id="event-dialog">' in out and "Scripts loaded in this order: js/app.js" in out


def test_page_missing_a_planned_script_is_a_file_problem():
    from se_agents.code_agent import file_problems
    raw = plan_reply()
    raw["files"].append({"path": "todo_app/static/app.js", "purpose": "UI.", "classes": [],
                         "req_ids": [], "depends_on": []})
    plan = CodePlan.model_validate(raw)
    page = plan.file("todo_app/static/index.html")
    assert "missing: todo_app/static/app.js" in file_problems(page, "<html></html>", plan)[0]
    assert file_problems(page, '<html><script src="app.js"></script></html>', plan) == []
