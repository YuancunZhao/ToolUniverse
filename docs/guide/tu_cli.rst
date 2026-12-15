tu — ToolUniverse CLI
=====================

``tu`` is the command-line interface for ToolUniverse. It mirrors the compact-mode MCP tools so you can discover and call tools directly from your shell.

.. code-block:: bash

   tu <command> [options]

Output is human-readable by default. Add ``--json`` for pretty JSON or ``--raw`` for compact JSON (pipe-friendly).

---

Commands
--------

list
~~~~

List available tools. Default view shows category counts; add ``--categories`` to list tools within a category.

.. code-block:: bash

   tu list                               # category overview
   tu list --categories uniprot          # tools in a category
   tu list --mode basic --limit 20       # names + descriptions
   tu list --mode custom --fields name type category

Modes: ``names``, ``categories`` (default), ``basic``, ``by_category``, ``summary``, ``custom``

tools
~~~~~

Print the full manifest of the tools **this process actually loaded**. ``tu list`` is a catalogue browser; ``tu tools`` answers a different question — *is this installation the same as that one?* It lists every loaded tool, sorted by name and with no paging, and adds a SHA-256 of each tool's calling contract and of the whole list, together with the interpreter, code path, environment and cache locations that produced it.

.. code-block:: bash

   tu tools                                    # summary, then one row per tool
   tu tools --json > cli.json                  # the whole document
   tu tools --raw | jq -r '.manifest_sha256'   # one digest for the whole list
   tu tools --json | jq -r '.tools[] | select(.availability != "available") | .name'

Tools the catalogue declares but this process did not load, because a variable they require is not set, are listed separately under ``gated`` with the names of those variables. A value is never read.

What the document holds
^^^^^^^^^^^^^^^^^^^^^^^

.. list-table::
   :header-rows: 1
   :widths: 22 78

   * - Key
     - What it says
   * - ``runtime``
     - The interpreter (``python_executable``, ``python_version``), the package that was imported (``module_file``), the launcher that was invoked (``argv0``), and two versions. ``tooluniverse_version`` is the installed distribution's metadata — the number ``tu --version`` prints. ``pyproject_version`` is the version declared by the checkout the imported code came from, and is ``null`` for an installed wheel. ``distribution`` says where that distribution was installed from: a path on this machine, or just ``remote``. The install URL itself is never repeated, because it can carry a password or a signed token.
   * - ``environment.variables``
     - A fixed list of non-secret settings — paths and on/off switches such as ``TOOLUNIVERSE_HOME``, ``TOOLUNIVERSE_CACHE_DIR``, ``TOOLUNIVERSE_CSPEC_RUNTIME_DIR`` and ``TOOLUNIVERSE_LIGHT_IMPORT`` — as this process sees them, or ``null`` when unset. Nothing that can hold a credential is read.
   * - ``load``
     - The workspace directory, whether it exists, whether a ``profile.yaml`` is active, and how many tool files the engine was pointed at.
   * - ``cache``
     - Where this process writes cached state: the result cache (``result_cache_path``) and the CSpec runtime directory (``cspec_runtime_dir``), with whether the latter exists and how many receipts it holds. ``cspec_runtime_dir_access_writable`` is what ``access()`` reports for that directory or its nearest existing parent. It is not a write test: a sandbox can refuse a write that ``access()`` allows.
   * - ``summary``
     - Counts: tools loaded, how many of them are available, unavailable or unknown, categories, and tools gated.
   * - ``gated``
     - Not loaded: ``name``, whether any **one** of the listed variables is enough (``any_of``), and the variable names.
   * - ``tools``
     - Loaded: ``name``, ``category``, ``type``, ``availability``, ``reasons`` and ``contract_sha256`` for every tool, sorted by name.
   * - ``manifest_sha256``
     - A digest of ``tools`` and of nothing else in the document.

There is no timestamp and nothing random in the document. The same environment produces the same bytes, so two manifests can be compared with ``diff``. It does contain absolute paths from the machine that produced it — the home directory, interpreters, caches — so read one over before attaching it to an issue.

Availability is a local check
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``availability`` says what can be established without calling anything. No tool is run, no request is made and nothing is written.

- ``available`` — nothing the tool declares is missing here. This does **not** say that a remote service is up or that a call will succeed.
- ``unavailable`` — a requirement the tool declares is unmet, named in ``reasons``: a required variable that is not set (``missing_api_key``); a package in ``required_packages`` that is neither importable nor installed (``missing_package``); or a binary in ``required_binaries`` that is neither on ``PATH`` nor pointed to, through its override variable, at an executable file (``missing_binary``).
- ``unknown`` — the implementation ``type`` is in no registry this process has populated. The engine falls back to a full scan when such a tool is called, so it is not known to be broken, only not known to be present.

A tool withheld at load time for a missing credential is not in ``tools`` at all. Look for it in ``gated``.

The two digests
^^^^^^^^^^^^^^^

Both are a SHA-256 over compact JSON with sorted keys and ASCII escapes:

.. code-block:: python

   hashlib.sha256(
       json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
   ).hexdigest()

- ``contract_sha256`` is that over a tool's calling contract: ``name``, ``description``, ``parameter`` and ``return_schema``, taken from the loaded configuration. Where the definition was loaded from (``source_file``), its category, its implementation ``type`` and its examples are not part of it, so the same tool in two checkouts digests alike. The loaded configuration is the schema arguments are validated against. ``get_tool_info`` returns a rewritten ``parameter`` — nested ``required`` lists come back as ``true`` — so a digest computed from what an MCP client sees will not match this one.
- ``manifest_sha256`` is that over the ``tools`` array exactly as printed. Equal digests mean the same tools with the same contracts and the same availability. Interpreters, paths, environment and caches are not part of it, so two installations on different interpreters can agree.

grep
~~~~

Search tools by text or regex.

.. code-block:: bash

   tu grep protein                       # substring search in names
   tu grep protein --field description
   tu grep '^UniProt' --mode regex

Fields: ``name`` (default), ``description``, ``type``, ``category``

find
~~~~

Find tools by natural-language query (keyword scoring, no API key needed).

.. code-block:: bash

   tu find 'protein structure analysis'
   tu find 'search for drug targets' --limit 5
   tu find 'gene expression' --categories GTEx ENCODE

info
~~~~

Show the schema for one or more tools.

.. code-block:: bash

   tu info UniProt_get_entry_by_accession
   tu info UniProt_get_entry_by_accession --detail brief
   tu info UniProt_get_entry_by_accession ChEMBL_get_molecule

run
~~~

Execute a tool. Arguments can be ``key=value`` pairs or a JSON string.

.. code-block:: bash

   tu run UniProt_get_entry_by_accession accession=P12345
   tu run list_tools '{"mode": "categories"}'

test
~~~~

Test a tool with example inputs and report pass/fail.

.. code-block:: bash

   tu test Dryad_search_datasets              # use built-in example inputs
   tu test MyAPI_search '{"q": "test"}'       # custom input

status
~~~~~~

Show how many tools are loaded and the top categories.

.. code-block:: bash

   tu status

report
~~~~~~

Work out whether a misbehaving tool or skill is a defect in ToolUniverse, and
if it is, print the issue for you to review and send. A plain **suggestion** to
improve a tool or skill is welcome too. **It sends nothing** — it prints the
issue body and a link to the blank issue form for you to paste it into.

Most tool failures are not defects here: a rate limit, an anti-bot wall, an
upstream outage, a missing API key or an argument the tool rejected are none of
them ours. ``tu report`` names which kind you have and what to do instead, so
the reportable minority stays visible.

It reproduces the call first, using the tool's own first test example unless
you pass ``--arguments``. Credentials, email addresses and home directories are
masked before the report is assembled, and the number masked is printed.

.. code-block:: bash

   tu report BiGG_get_model
   tu report UniProt_get_entry_by_accession --arguments '{"accession": "P05067"}'
   tu report Monarch_get_disease --kind wrong_result \
       --note "the search named for mouse returned no mouse gene" --no-run
   tu report --skill tooluniverse:literature-sweep --kind suggestion \
       --note "the ranked table should show the publication year"

``--kind`` accepts ``tool_failure`` (default), ``wrong_result``,
``declaration_mismatch``, ``documentation``, ``suggestion`` and ``other``. A
wrong answer that came back as a success, and a ``suggestion``, both leave no
error text to classify, so for those ``--note`` is the only evidence there is
and nothing is reportable without it. Pass ``--skill <name>`` instead of a tool
name to report a skill; the call is not reproduced for a skill.

``--prefill-url`` additionally prints a link with the issue fields already
filled in. It is off by default, and that is the whole point of the default: a
prefilled form carries its fields in the query string, so **opening that link
hands the report to GitHub before you press Submit** — the failing call's
arguments with it, which may say what you are researching — and closing the tab
does not take it back. A URL also travels further than a document: it looks
like an address, so it gets pasted into chats and tickets, carrying the report
along. The body is printed either way, and pasting it yourself sends nothing
until you submit.

The same thing is available to an agent as the ``ToolUniverse_report_problem``
tool.

build
~~~~~

Regenerate the static tool registry and coding-API wrapper files. Output defaults to ``.tooluniverse/coding_api/``; use ``--output`` to override.

.. code-block:: bash

   tu build
   tu build --output ./my_tools

serve
~~~~~

Start the MCP stdio server (equivalent to running ``tooluniverse``).

.. code-block:: bash

   tu serve

Comparing installations
-----------------------

The same tool name can be served by three different processes, each with its own interpreter, checkout, environment and caches. ``tu list`` cannot say which of them answered. ``tu tools --json`` can, because it reports all four.

.. list-table::
   :header-rows: 1
   :widths: 15 29 27 29

   * -
     - MCP stdio server
     - CLI
     - Plugin
   * - Started by
     - ``tooluniverse`` (compact mode by default), ``tu serve``, or ``tooluniverse-smcp-stdio``
     - ``tu`` on ``PATH``, ``<venv>/bin/tu``, or ``python -m tooluniverse.cli``
     - ``uvx tooluniverse``, as each plugin's ``.mcp.json`` declares
   * - Version
     - That of the installation the launched command belongs to
     - What ``tu --version`` prints: the installed distribution's metadata. An older editable install can answer while a newer checkout is first on ``PYTHONPATH``; ``runtime`` reports both.
     - Whatever ``uv`` resolved when it built the environment for that requirement. It stays until that environment is rebuilt.
   * - Interpreter and code
     - Those of the installation the launched command belongs to
     - Those of the ``tu`` found first on ``PATH``. A wrapper script can pin both.
     - Those of the environment ``uv`` built, independent of the ``tu`` on ``PATH``.
   * - Environment
     - The launching process's. A desktop application does not run a shell profile, so a variable exported in ``.zshrc`` is absent there, and every tool that needs it is gated.
     - Your shell's.
     - The host application's, plus the plugin's ``env`` block, which sets only what it lists.
   * - Caches
     - Resolved from that environment.
     - Resolved from your shell's.
     - Resolved from the host application's. A receipt the server wrote is readable from a CLI only when both resolve the same ``cspec_runtime_dir``.
   * - How tools are reached
     - Through the gateway: ``list_tools`` → ``get_tool_info`` → ``execute_tool``
     - Directly: ``tu run TOOL``
     - Through the gateway, as for any MCP server.
   * - Its manifest
     - ``tu tools --json``, run with the server's interpreter and environment
     - ``tu tools --json``
     - ``uvx --from tooluniverse tu tools --json``

The two caches are resolved independently. ``TOOLUNIVERSE_CACHE_DIR`` moves the result cache; the CSpec runtime directory follows ``TOOLUNIVERSE_CSPEC_RUNTIME_DIR`` and its own default, not ``TOOLUNIVERSE_CACHE_DIR``. A wrapper that redirects the result cache therefore leaves CSpec receipts where they were. The ``cache`` block reports both as the process resolved them, so read it rather than assume one variable moved both.

Reading a difference
~~~~~~~~~~~~~~~~~~~~

1. ``manifest_sha256``. Equal means the same tools, contracts and availability; nothing else in the document affects it.
2. ``tools``, by name. A tool present in one and absent from the other is a different checkout, or a selection narrowed at start-up. The same name with a different ``contract_sha256`` is the contract itself drifting. The same name with a different ``availability`` is the environment, and ``reasons`` says what is missing.
3. ``gated``. A tool loaded in one process and gated in the other is a variable the other environment does not have.
4. ``runtime`` and ``cache``. The version, path and cache differences behind everything above.

Two limits:

- ``tu tools`` describes the **default** load: everything the catalogue holds, under the workspace and environment of the run. A server started with ``--categories``, ``--include-tools`` or ``--load`` serves a narrower selection, which the command does not reproduce. To compare against such a server, take the names its ``list_tools`` returns and look those up in ``tools``.
- ``tu tools`` reports the process it runs in. To describe a server or a plugin, run it in that environment and let the result confirm you did: ``python_executable`` and ``module_file`` should be that environment's, not your shell's. An installation that rejects the command with ``invalid choice: 'tools'`` predates it.

---

See Also
--------

- :doc:`toolspace` — configure which tools load via ``profile.yaml``
- :doc:`building_ai_scientists/compact_mode` — compact mode in MCP
