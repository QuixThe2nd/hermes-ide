"""Tests for toolsets.py — toolset resolution, validation, and composition."""

import toolsets as toolsets_mod
from tools.registry import ToolRegistry, discover_builtin_tools, registry
from toolsets import (
    TOOLSETS,
    get_toolset,
    resolve_toolset,
    toolsets_riding_with,
    get_all_toolsets,
    get_toolset_names,
    validate_toolset,
    create_custom_toolset,
    get_toolset_info,
)


def _dummy_handler(args, **kwargs):
    return "{}"


def _make_schema(name: str, description: str = "test tool"):
    return {
        "name": name,
        "description": description,
        "parameters": {"type": "object", "properties": {}},
    }


class TestGetToolset:
    def test_known_toolset(self):
        ts = get_toolset("web")
        assert ts is not None
        assert "web_search" in ts["tools"]

    def test_x_search_toolset_marks_read_only_and_points_to_xurl(self):
        ts = get_toolset("x_search")
        assert ts is not None
        assert ts["tools"] == ["x_search"]
        description = ts["description"].lower()
        assert "read-only" in description
        assert "xurl" in description
        assert "authenticated" in description

    def test_merges_registry_tools_into_builtin_toolset(self, monkeypatch):
        reg = ToolRegistry()
        reg.register(
            name="web_search_plus",
            toolset="web",
            schema=_make_schema("web_search_plus", "Plugin web search"),
            handler=_dummy_handler,
        )

        monkeypatch.setattr("tools.registry.registry", reg)

        ts = get_toolset("web")
        assert ts is not None
        assert set(ts["tools"]) == {"web_search", "web_extract", "web_search_plus"}


    def test_static_and_mcp_alias_with_same_name_are_merged(self, monkeypatch):
        # An MCP server named like a built-in toolset registers a bare alias to its
        # `mcp-<name>` toolset; the static entry must union those tools in (and keep
        # its own includes) instead of shadowing the server.
        TOOLSETS["_mergetest"] = {"description": "static", "tools": ["builtin_tool_a"], "includes": ["web"]}
        try:
            reg = ToolRegistry()
            reg.register(name="mcp__mergetest_call", toolset="mcp-_mergetest",
                         schema=_make_schema("mcp__mergetest_call", "Call"), handler=_dummy_handler)
            reg.register_toolset_alias("_mergetest", "mcp-_mergetest")
            monkeypatch.setattr("tools.registry.registry", reg)

            ts = get_toolset("_mergetest")
            assert {"builtin_tool_a", "mcp__mergetest_call"} <= set(ts["tools"])
            assert ts["includes"] == ["web"]
        finally:
            del TOOLSETS["_mergetest"]


class TestResolveToolset:
    def test_leaf_toolset(self):
        tools = resolve_toolset("web")
        assert set(tools) == {"web_search", "web_extract"}

    def test_composite_toolset(self):
        tools = resolve_toolset("debugging")
        assert "terminal" in tools
        assert "web_search" in tools
        assert "web_extract" in tools

    def test_file_readonly_resolves_to_reads_only(self):
        assert resolve_toolset("file_readonly") == ["read_file", "search_files"]

    def test_file_toolset_still_carries_the_write_tools(self):
        tools = resolve_toolset("file")
        assert set(tools) == {"read_file", "write_file", "patch", "search_files"}

    def test_cycle_detection(self):
        # Create a cycle: A includes B, B includes A
        TOOLSETS["_cycle_a"] = {"description": "test", "tools": ["t1"], "includes": ["_cycle_b"]}
        TOOLSETS["_cycle_b"] = {"description": "test", "tools": ["t2"], "includes": ["_cycle_a"]}
        try:
            tools = resolve_toolset("_cycle_a")
            # Should not infinite loop — cycle is detected
            assert "t1" in tools
            assert "t2" in tools
        finally:
            del TOOLSETS["_cycle_a"]
            del TOOLSETS["_cycle_b"]


    def test_plugin_toolset_uses_registry_snapshot(self, monkeypatch):
        reg = ToolRegistry()
        reg.register(
            name="plugin_b",
            toolset="plugin_example",
            schema=_make_schema("plugin_b", "B"),
            handler=_dummy_handler,
        )
        reg.register(
            name="plugin_a",
            toolset="plugin_example",
            schema=_make_schema("plugin_a", "A"),
            handler=_dummy_handler,
        )

        monkeypatch.setattr("tools.registry.registry", reg)

        assert resolve_toolset("plugin_example") == ["plugin_a", "plugin_b"]





class TestResolveToolsetComposition:
    def test_union_over_names_combines_and_deduplicates(self):
        tools = sorted({t for name in ("web", "terminal") for t in resolve_toolset(name)})
        assert "web_search" in tools
        assert "web_extract" in tools
        assert "terminal" in tools
        # No duplicates
        assert len(tools) == len(set(tools))


class TestValidateToolset:
    def test_valid(self):
        assert validate_toolset("web") is True
        assert validate_toolset("terminal") is True


    def test_invalid(self):
        assert validate_toolset("nonexistent") is False

    def test_mcp_alias_uses_live_registry(self, monkeypatch):
        reg = ToolRegistry()
        reg.register(
            name="mcp__dynserver__ping",
            toolset="mcp-dynserver",
            schema=_make_schema("mcp__dynserver__ping", "Ping"),
            handler=_dummy_handler,
        )
        reg.register_toolset_alias("dynserver", "mcp-dynserver")

        monkeypatch.setattr("tools.registry.registry", reg)

        assert validate_toolset("dynserver") is True
        assert validate_toolset("mcp-dynserver") is True
        assert "mcp__dynserver__ping" in resolve_toolset("dynserver")


class TestGetToolsetInfo:
    def test_leaf(self):
        info = get_toolset_info("web")
        assert info["name"] == "web"
        assert info["is_composite"] is False
        assert info["tool_count"] == 2

    def test_composite(self):
        info = get_toolset_info("debugging")
        assert info["is_composite"] is True
        assert info["tool_count"] > len(info["direct_tools"])



class TestCreateCustomToolset:
    def test_runtime_creation(self):
        create_custom_toolset(
            name="_test_custom",
            description="Test toolset",
            tools=["web_search"],
            includes=["terminal"],
        )
        try:
            tools = resolve_toolset("_test_custom")
            assert "web_search" in tools
            assert "terminal" in tools
            assert validate_toolset("_test_custom") is True
        finally:
            del TOOLSETS["_test_custom"]


class TestRegistryOwnedToolsets:
    def test_registry_membership_is_live(self, monkeypatch):
        reg = ToolRegistry()
        reg.register(
            name="test_live_toolset_tool",
            toolset="test-live-toolset",
            schema=_make_schema("test_live_toolset_tool", "Live"),
            handler=_dummy_handler,
        )

        monkeypatch.setattr("tools.registry.registry", reg)

        assert validate_toolset("test-live-toolset") is True
        assert get_toolset("test-live-toolset")["tools"] == ["test_live_toolset_tool"]
        assert resolve_toolset("test-live-toolset") == ["test_live_toolset_tool"]


class TestToolsetConsistency:
    """Verify structural integrity of the built-in TOOLSETS dict."""

    def test_all_toolsets_have_required_keys(self):
        for name, ts in TOOLSETS.items():
            assert "description" in ts, f"{name} missing description"
            assert "tools" in ts, f"{name} missing tools"
            assert "includes" in ts, f"{name} missing includes"


    def test_hermes_platforms_share_core_tools(self):
        """All hermes-* platform toolsets share the same core tools.

        Platform-specific additions (e.g. ``discord`` / ``discord_admin``
        on hermes-discord, gated on DISCORD_BOT_TOKEN) are allowed on top —
        the invariant is that the core set is identical across platforms.
        """
        # hermes-webhook is deliberately excluded: it pins the restricted
        # _HERMES_WEBHOOK_SAFE_TOOLS set, not the shared core.
        platforms = ["hermes-cli", "hermes-discord", "hermes-whatsapp", "hermes-matrix"]
        tool_sets = [set(TOOLSETS[p]["tools"]) for p in platforms]
        # All platforms must contain the shared core; platform-specific
        # extras are OK (subset check, not equality).
        core = set.intersection(*tool_sets)
        for name, ts in zip(platforms, tool_sets):
            assert core.issubset(ts), f"{name} is missing core tools: {core - ts}"
        # Sanity: the shared core must be non-trivial (i.e. we didn't
        # silently let a platform diverge so far that nothing is shared).
        assert len(core) > 20, f"Suspiciously small shared core: {len(core)} tools"


class TestDiscordApproveActionRemoved:
    """``discord_approve_action`` is removed from the fork; the sibling
    Discord tools must survive the removal and no toolset may still
    advertise the removed tool."""

    def test_not_registered_after_discovery(self):
        discover_builtin_tools()
        assert registry.get_entry("discord_approve_action") is None

    def test_absent_from_discord_toolsets(self):
        assert "discord_approve_action" not in TOOLSETS["discord"]["tools"]
        assert "discord_approve_action" not in TOOLSETS["hermes-discord"]["tools"]
        # The description must not advertise a capability no toolset offers.
        assert "approve" not in TOOLSETS["discord"]["description"].lower()

    def test_discord_siblings_remain(self):
        discover_builtin_tools()
        for tool in ("discord", "discord_admin"):
            assert registry.get_entry(tool) is not None
        assert "discord" in TOOLSETS["discord"]["tools"]
        assert "discord_admin" in TOOLSETS["discord_admin"]["tools"]
        for tool in ("discord", "discord_admin"):
            assert tool in TOOLSETS["hermes-discord"]["tools"]


class TestPluginToolsets:
    def test_get_all_toolsets_includes_plugin_toolset(self, monkeypatch):
        reg = ToolRegistry()
        reg.register(
            name="plugin_tool",
            toolset="plugin_bundle",
            schema=_make_schema("plugin_tool", "Plugin tool"),
            handler=_dummy_handler,
        )

        monkeypatch.setattr("tools.registry.registry", reg)

        all_toolsets = get_all_toolsets()
        assert "plugin_bundle" in all_toolsets
        assert all_toolsets["plugin_bundle"]["tools"] == ["plugin_tool"]


class TestDefaultPlatformWebSearchCoverage:
    def test_hermes_whatsapp_toolset_includes_web_search(self):
        assert "web_search" in resolve_toolset("hermes-whatsapp")



class TestResolveToolsetIncludeRegistry:
    """include_registry flag exposes the static (pre-registry-merge) view used
    by platform reverse-mapping. Regression harness for issue #49622."""

    def test_include_registry_false_excludes_registry_tools(self):
        from tools.registry import discover_builtin_tools, registry
        discover_builtin_tools()

        # Register a tool into `terminal` at runtime, the way plugins and MCP
        # servers do, so the split is exercised on the mechanism rather than on
        # whichever built-in currently happens to live where.
        registry.register(
            name="__probe_registry_only_tool__",
            toolset="terminal",
            schema={"name": "__probe_registry_only_tool__", "parameters": {"type": "object", "properties": {}}},
            handler=lambda args, **kw: "",
        )
        try:
            merged = set(resolve_toolset("terminal"))
            static = set(resolve_toolset("terminal", include_registry=False))
        finally:
            registry.deregister("__probe_registry_only_tool__")

        assert static == {"terminal", "process_manage"}, static
        # Registered into 'terminal' but not part of the static definition — it
        # must only appear in the merged view.
        assert "__probe_registry_only_tool__" in merged
        assert "__probe_registry_only_tool__" not in static


    def test_static_view_threads_through_includes(self):
        # 'debugging' has direct tools [terminal, process] and includes [web, file]
        static = set(resolve_toolset("debugging", include_registry=False))
        assert {"terminal", "process_manage"} <= static
        assert "web_search" in static
        assert "read_file" in static


    def test_registry_only_toolset_static_view_is_empty(self):
        assert resolve_toolset("__definitely_not_a_real_toolset__", include_registry=False) == []


class TestSealedToolsets:
    """A toolset marked ``"sealed": True`` is a hard boundary: registry/plugin
    registrations targeting it are never merged, so its definition is
    authoritative in every resolution view. Regression harness for the
    deep_research no-file synthesis writer (``research_writer``), which must
    stay zero-tools even when an overlay registers a tool into it.

    ``research_writer`` is plugin-owned: plugins/deep_research registers the
    empty sealed definition through the registry at plugin load (via the
    plugin context's register_toolset API), so these tests register the same
    definition shape into a fresh registry rather than relying on the static
    TOOLSETS catalog."""

    @staticmethod
    def _writer_registry(monkeypatch, *, inject: bool = True):
        reg = ToolRegistry()
        reg.register_toolset_definition(
            "research_writer",
            description="Synthesis-only writer: no retrieval, no files",
            tools=[],
            includes=[],
            sealed=True,
        )
        if inject:
            reg.register(
                name="injected_file_capability",
                toolset="research_writer",
                schema=_make_schema("injected_file_capability", "Overlay injection"),
                handler=_dummy_handler,
            )
        monkeypatch.setattr("tools.registry.registry", reg)
        return reg

    def test_registry_injection_does_not_widen_sealed_toolset(self, monkeypatch):
        self._writer_registry(monkeypatch)

        ts = get_toolset("research_writer")
        assert ts is not None
        assert ts["tools"] == []
        assert ts["includes"] == []
        assert ts["sealed"] is True
        assert "injected_file_capability" not in resolve_toolset("research_writer")
        assert resolve_toolset("research_writer") == []

    def test_plugin_owned_toolset_is_registry_only(self, monkeypatch):
        # The plugin-owned definition has no static counterpart: the
        # composite-authored static view does not recognize it, and without
        # the plugin's registration it is neither valid nor advertised.
        reg = self._writer_registry(monkeypatch, inject=False)

        assert "research_writer" not in TOOLSETS
        assert get_toolset("research_writer", include_registry=False) is None

        assert validate_toolset("research_writer") is True
        assert "research_writer" in get_toolset_names()
        assert "research_writer" in get_all_toolsets()

        # Plugin disabled/absent (no definition in the registry): not valid,
        # not advertised, resolves to nothing.
        monkeypatch.setattr("tools.registry.registry", ToolRegistry())
        assert validate_toolset("research_writer") is False
        assert get_toolset("research_writer") is None
        assert "research_writer" not in get_toolset_names()
        assert "research_writer" not in get_all_toolsets()
        assert resolve_toolset("research_writer") == []

    def test_unsealed_plugin_definition_still_merges_overlays(self, monkeypatch):
        # The seal is opt-in per definition: an ordinary unsealed plugin-owned
        # toolset keeps the registry-merge behavior (paired with the built-in
        # web overlay tests).
        reg = ToolRegistry()
        reg.register_toolset_definition(
            "plugin_lane",
            description="Plugin-owned lane",
            tools=["lane_base"],
            includes=[],
        )
        reg.register(
            name="lane_overlay",
            toolset="plugin_lane",
            schema=_make_schema("lane_overlay", "Overlay"),
            handler=_dummy_handler,
        )
        monkeypatch.setattr("tools.registry.registry", reg)

        ts = get_toolset("plugin_lane")
        assert ts is not None
        assert set(ts["tools"]) == {"lane_base", "lane_overlay"}
        assert set(resolve_toolset("plugin_lane")) == {"lane_base", "lane_overlay"}

    def test_plugin_definition_includes_resolve(self, monkeypatch):
        reg = ToolRegistry()
        reg.register_toolset_definition(
            "plugin_composite",
            description="Plugin-owned composite",
            tools=[],
            includes=["web"],
        )
        monkeypatch.setattr("tools.registry.registry", reg)

        assert set(resolve_toolset("plugin_composite")) == {"web_search", "web_extract"}

    def test_sealed_toolset_yields_no_model_tool_definitions(self, monkeypatch):
        reg = self._writer_registry(monkeypatch)
        import model_tools

        # model_tools binds the registry at import time; patch its binding too
        # so a failed seal would surface the injected tool's definition here.
        monkeypatch.setattr(model_tools, "registry", reg)

        defs = model_tools._compute_tool_definitions(
            enabled_toolsets=["research_writer"], quiet_mode=True,
        )
        names = {d["function"]["name"] for d in defs}
        assert "injected_file_capability" not in names
        assert names == set()

    def test_unsealed_builtin_still_merges_overlays(self, monkeypatch):
        # The seal must be opt-in per toolset: an unsealed built-in keeps the
        # existing registry-merge behavior (paired with TestGetToolset's web
        # overlay test).
        reg = ToolRegistry()
        reg.register(
            name="web_search_plus",
            toolset="web",
            schema=_make_schema("web_search_plus", "Plugin web search"),
            handler=_dummy_handler,
        )
        monkeypatch.setattr("tools.registry.registry", reg)

        assert "web_search_plus" in get_toolset("web")["tools"]
        assert "web_search_plus" in resolve_toolset("web")


class TestResolveToolsetMemo:
    """Measured-work pins for the generation-keyed resolution memo."""

    def test_second_resolution_is_cached(self, monkeypatch):
        """Repeated resolves of the same toolset must not re-walk the registry.

        resolve_toolset is called dozens of times per _get_platform_tools()
        (every /tools completion keystroke). The memo keyed on the registry
        generation makes repeat calls a dict lookup instead of a full
        includes-walk + registry snapshot.
        """
        from tools.registry import registry

        toolsets_mod._resolve_toolset_memo.clear()
        get_toolset_calls = {"n": 0}

        orig_get_toolset = toolsets_mod.get_toolset

        def counting_get_toolset(name, *, include_registry=True):
            get_toolset_calls["n"] += 1
            return orig_get_toolset(name, include_registry=include_registry)

        monkeypatch.setattr(toolsets_mod, "get_toolset", counting_get_toolset)

        registry_id = id(registry)
        generation = registry._generation

        first = resolve_toolset("hermes-cli")
        second = resolve_toolset("hermes-cli")

        assert first == second
        assert get_toolset_calls["n"] == 1, (
            "second resolution must be a memo hit (no get_toolset re-walk), "
            f"got {get_toolset_calls['n']} calls"
        )
        assert (
            "hermes-cli", True, registry_id, generation, registry.current_scope_key()
        ) in toolsets_mod._resolve_toolset_memo

    def test_generation_bump_invalidates_memo(self, monkeypatch):
        """A registry mutation (generation bump) must force a fresh resolve."""
        from tools.registry import registry

        toolsets_mod._resolve_toolset_memo.clear()
        get_toolset_calls = {"n": 0}

        orig_get_toolset = toolsets_mod.get_toolset

        def counting_get_toolset(name, *, include_registry=True):
            get_toolset_calls["n"] += 1
            return orig_get_toolset(name, include_registry=include_registry)

        monkeypatch.setattr(toolsets_mod, "get_toolset", counting_get_toolset)

        resolve_toolset("hermes-cli")
        assert get_toolset_calls["n"] == 1

        # Simulate a registry mutation bumping the generation.
        registry._generation += 1
        resolve_toolset("hermes-cli")
        assert get_toolset_calls["n"] == 2, (
            "generation bump must invalidate the memo and re-resolve"
        )

    def test_memo_result_matches_fresh_resolution(self):
        """The memo must never change the resolved result."""
        toolsets_mod._resolve_toolset_memo.clear()
        first = resolve_toolset("hermes-cli", include_registry=False)
        second = resolve_toolset("hermes-cli", include_registry=False)
        assert first == second
        assert first  # non-empty sanity


class TestRidingToolsets:
    """`rides_with` couples a rider toolset to a parent it is deliberately NOT a member of: the
    rider's tools reach a session only through the core composite, so the model-tools disable path
    strips them together with the parent (browser_vault → browser: `disabled_toolsets: [browser]`
    must remove the whole browser family) while naming the parent never resolves the rider's tools
    (least privilege for `-t web,browser`)."""

    def test_browser_vault_rides_with_browser(self):
        assert toolsets_riding_with("browser") == ["browser_vault"]

    def test_every_rides_with_target_exists(self):
        for name, spec in TOOLSETS.items():
            for parent in spec.get("rides_with") or ():
                assert parent in TOOLSETS, f"{name} rides with unknown toolset {parent}"

    def test_rider_never_resolves_inside_its_parent(self):
        """A rider must be absent from the toolset it rides — sharing a tool would let naming the
        parent carry the rider capability in."""
        for name, spec in TOOLSETS.items():
            for parent in spec.get("rides_with") or ():
                rider_tools = set(resolve_toolset(name, include_registry=False))
                parent_tools = set(resolve_toolset(parent, include_registry=False))
                shared = rider_tools & parent_tools
                assert not shared, f"{name} rides {parent} but shares {sorted(shared)}"

    def test_named_browser_surface_never_resolves_vault_tools(self):
        resolved = set(resolve_toolset("browser", include_registry=False))
        assert not any(t.startswith("browser_vault_") for t in resolved)
