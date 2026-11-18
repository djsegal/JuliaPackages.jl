#!/usr/bin/env python3
"""Merge verified forge projects into a registered package snapshot."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha1, sha256
import json
from pathlib import Path
import re
from urllib.parse import quote, urlsplit

from binary_artifacts import normalize_platforms, registry_label
from check_manual_links import observed_manuals
from github_catalog import github_repo, matching_metadata
from pkgeval_feed import (RUN_ROOT, STATUSES, load_snapshot_history, read_bounded as read_pkgeval,
                          read_report, report_url, restore_historical_results)
from recover_release_trees import (ARCHIVE_LIMIT_OUTCOMES, exact_archive_project, git_object, open_archive,
                                   receipt_archive_path, receipt_limit)
from release_tags import accepted as accepted_release_tag, read_projection as read_release_tags
from reviewed_intake import (CODEBERG, EMSE, GITHUB, HEX40, PROJECT_FILES, SCOPE_MANIFEST, add_topics, bare_fields,
                             match_license_files, merge_bare_files, release_coordinate, reviewed_bare_project, reviewed_discovery, reviewed_archived_origin,
                             reviewed_project_conflict, reviewed_readme_locator, reviewed_current_readme, reviewed_source_scope, staged_paths, staged_rows,
                             wrapped_software_authority)
from runtime_projection import observations as runtime_observations
from registry_census import apply_registry_authority, fixture_registries, reviewed_origins, verified_public_origin

CHECKPOINTS = Path(__file__).resolve().parents[1] / "docs/evidence"
SELECTED_ASSERTION = CHECKPOINTS / "1377zzh/selected-assertion.json"
PUBLISHER_SUITES = tuple(CHECKPOINTS / f"{checkpoint}/upstream-test.json"
                         for checkpoint in ("1377zzg", "1377zzi", "1377zzj", "1377zzk", "1377zzl", "1377zzp", "1377zzt"))

GENERAL = "23338594-aafe-5451-b93e-139f81909106"
DATA = Path(__file__).resolve().parents[1] / "data"
STDLIB_INPUTS = (DATA / "stdlib-sources.json", DATA / "stdlib-doc-symbols.json", DATA / "stdlib-manual-anchors.json")
RECOVERED_REGISTRY_SOURCES = DATA / "registry-source-recovery.json"
FIXTURE_EXCLUSIONS = DATA / "fixture-exclusions.json"
PROJECT_INPUTS = (DATA / "stdlib-project-declarations.jsonl", DATA / "unregistered-project-declarations.jsonl")
PROJECT_SCOPE_REVIEWS = DATA / "project-scope-reviews.json"
SOURCE_RELATIONSHIPS = DATA / "source_relationships.jsonl"
SHARED_PURPOSE_REVIEWS = DATA / "shared-purpose-reviews.json"
REVIEWED_SOURCE_HISTORY = DATA.parent / "docs/evidence/1377y/source-history.jsonl"
ALTERNATE_SOURCE_HISTORY = DATA.parent / "docs/evidence/1377zc/source-history.jsonl"
PUBLISHER_MIGRATIONS = CHECKPOINTS / "1377zzu/publisher-migrations.jsonl"
EDITORIAL_V = CHECKPOINTS / "1377zzv"
EDITORIAL_W = CHECKPOINTS / "1377zzw"
EDITORIAL_X = CHECKPOINTS / "1377zzx"
EDITORIAL_Y = CHECKPOINTS / "1377zzy"
EDITORIAL_Z = CHECKPOINTS / "1377zzz"
EDITORIAL_ZA = CHECKPOINTS / "1377zzza"
EDITORIAL_ZB = CHECKPOINTS / "1377zzzb"
STABLE_RNG_RUNTIME = CHECKPOINTS / "1377zzu/stable-rng-runtime.json"
REVIEWED_LABELS = DATA.parent / "docs/evidence/1377y/reviewed-labels.jsonl"
DOCUMENTATION_INPUT = DATA / "readme-documentation.jsonl"
PUBLISHER_MANUALS = DATA.parent / "docs/evidence/1377zzf/publisher-manuals.jsonl"
PKGEVAL_HISTORY_BOOTSTRAP = CHECKPOINTS / "owner-pkgeval-history-37c93170/observations.jsonl"
CITATION_INPUT = DATA / "citation-metadata.jsonl"
ADVISORY_INPUT = DATA / "advisories-pilot.jsonl"
STDLIB_LABEL_INPUT = DATA / "stdlib-labels.jsonl"
STDLIB_PURPOSE = DATA / "stdlib-purpose.jsonl"
STDLIB_EXAMPLE_INPUTS = (DATA / "stdlib-example-receipt.json", DATA / "stdlib-examples.jl")
TAR_EXAMPLE_INPUTS = (DATA / "tar-roundtrip.json", DATA / "tar-roundtrip.jl")
RELEASE_PURPOSE_INPUT = DATA / "release-purpose-reviews.jsonl"
REGISTRY_SOURCE_CHECKS = DATA.parent / "docs/evidence/1377zq/registry-source-checks.json"
PARTIAL_REGISTRY = DATA.parent / "docs/evidence/1377zr/emmt-registry-exception.json"
REGISTRY_REDIRECTS = PARTIAL_REGISTRY.with_name("registry-origin-redirects.jsonl")
ACADEMIC_REGISTRY = PARTIAL_REGISTRY.with_name("academic-registry.json")
README_SOURCE_REVIEWS = DATA.parent / "docs/evidence/1377zn/readme-source-reviews.jsonl"


def add_pkgeval(record, report, origin):
    general = next((row for row in record["registrations"] if row["registry"]["uuid"] == GENERAL), None)
    if not general:
        return
    observation = report.get(general["name"])
    if not observation or observation["status"] not in STATUSES:
        return
    version = observation.get("version")
    release = general.get("versions", {}).get(version, {})
    tree = release.get("git-tree-sha1")
    if not tree or release.get("yanked"):
        return
    entry = {**origin, "registry": GENERAL, "uuid": record["uuid"], "tree": tree,
             "version": version, "status": observation["status"], "reason": observation.get("reason"),
             "duration_seconds": observation.get("duration"),
             "match_basis": "general_registry_name_and_version", "reported_name": general["name"],
             "log": origin["logs"] + quote(general["name"], safe="") + ".log"}
    conflict = next((row for row in record.get("release_identity_conflicts", [])
                     if release_coordinate(row) == release_coordinate(entry)), None)
    if conflict:
        entry["publisher_identity_conflict"] = {
            key: conflict[key] for key in ("status", "declared_uuid", "project_blob") if key in conflict
        }
    if version == record.get("latest_version"):
        record["pkgeval"] = entry
    else:
        record["historical_pkgeval"] = [entry]


def readme_reference(record):
    forge = record["forge"]
    raw = forge.pop("readme", None)
    if not raw:
        return None
    if "oid" in raw and raw.get("text") is not None:
        revision = forge.get("defaultBranchRef", {}).get("target", {}).get("oid")
        filename = raw.get("path", "README.md")
        if revision and isinstance(filename, str) and re.fullmatch(r"readme\.md", filename, re.I | re.ASCII):
            subdir = quote(record["subdir"], safe="/") + "/" if record.get("subdir") else ""
            result = {"source": f'{record["repository"]}/blob/{revision}/{subdir}{filename}',
                      "oid": raw["oid"], "revision": revision, "status": "observed"}
            if filename != "README.md":
                result["path"] = f'{record["subdir"]}/{filename}' if record.get("subdir") else filename
            return result
    if "data" in raw:
        data = raw["data"]
        revision = data.get("commit_id")
        if revision:
            return {"source": f'{record["repository"]}/-/blob/{revision}/README.md',
                    "oid": data["blob_id"], "revision": revision, "status": "observed"}
        if data.get("html_url"):
            return {"source": data["html_url"], "oid": data["sha"], "status": "observed"}
    return None


def source_key(url):
    return (url or "").lower().rstrip("/").removesuffix(".git")


def project_location(record):
    return source_key(record["repository"]), record["subdir"] or ""


def project_revision(record):
    return (((record.get("forge") or {}).get("defaultBranchRef") or {}).get("target") or {}).get("oid")


def publisher_project(record, declarations):
    result = {key: value for key, value in record.items() if key not in {"evidence", "publisher_head_rechecked"}}
    result["forge"] = dict(record["forge"])
    result["readme"] = readme_reference(result)
    if usage := result.pop("manifest_dependency", None):
        result["manifest_dependency"] = {**usage, "source": result["discovery_sources"][0]}
    result["project"] = {key: value for key, value in record["project"].items()
                         if key in {"version", "deps", "weakdeps", "extensions", "compat"}}
    for evidence in declarations:
        if (project_location(evidence) == project_location(record) and
                evidence["revision"] == project_revision(record) and
                evidence.get("name", record["name"]) == record["name"] and
                (not record.get("module_oid") or evidence["module"]["blob"] == record["module_oid"])):
            result["project_declarations"] = evidence
            break
    return result


def add_publisher_archive_proof(record, archived):
    origin = record["repository"]
    forge = record.get("forge") or {}
    if (not archived or record.get("subdir") or not CODEBERG.fullmatch(origin or "")
            or record.get("status") != "verified" or forge.get("isPrivate") is not False or forge.get("url") != origin):
        return
    declaration = record.get("project_declarations") or {}
    revision = project_revision(record)
    project_blob, module_blob = declaration.get("project_blob"), record.get("module_oid")
    if (declaration.get("verification") != "verified_pinned_forge_blobs"
            or declaration.get("revision") != revision or declaration.get("repository") != origin
            or (declaration.get("uuid"), declaration.get("name")) != (record["uuid"], record["name"])
            or (declaration.get("module") or {}).get("blob") != module_blob):
        return
    coordinate = (record["uuid"], record["name"], origin, revision, project_blob, module_blob)
    fields = ("uuid", "name", "repository", "revision", "project_blob", "module_oid")
    for row in archived:
        if row["relationship"] == "same_observed_publisher_head" and tuple(row[key] for key in fields) == coordinate:
            record["tree"] = row["tree"]
            record["project_blob"] = project_blob
            record["project_declarations"] = {**declaration, "tree": row["tree"],
                "verification": "verified_archive_pinned_blobs_at_live_publisher_head"}
            return


def reviewed_publisher_readme(record, row):
    repository, subdir = record["repository"], record["subdir"]
    revision = project_revision(record)
    declaration = record.get("project_declarations") or {}
    project_blob = declaration.get("project_blob")
    path = row.get("path", f"{subdir}/README.md" if subdir else "README.md")
    filename = path.rsplit("/", 1)[-1]
    if not re.fullmatch(r"readme\.md", filename, re.I | re.ASCII) or path != (f"{subdir}/{filename}" if subdir else filename):
        return None
    browse = "/-/blob/" if repository.startswith("https://gitlab.com/") else None
    if repository.startswith("https://codeberg.org/") and row.get("tree") == record.get("tree") and record.get("tree"):
        browse = "/src/commit/"
    if (re.fullmatch(r"https://git\.sr\.ht/~[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            and declaration.get("verification") == "verified_pinned_forge_blobs"
            and (declaration.get("uuid"), declaration.get("name"), declaration.get("repository"), declaration.get("revision"))
            == (record["uuid"], record["name"], repository, revision)):
        browse = "/blob/"
    if repository.startswith("https://github.com/"):
        browse = "/blob/"
        project_blob = record.get("project_blob") or project_blob
        if not HEX40.fullmatch(project_blob or "") or not HEX40.fullmatch(revision or ""):
            return None
    source_path = quote(path, safe="/")
    if ((row["name"], row["repository"], row["subdir"], row["revision"], row["module_oid"], row["project_blob"])
            != (record["name"], repository, subdir, revision, record.get("module_oid"), project_blob)
            or not record.get("module_oid") or not browse or row["status"] != "observed"
            or not HEX40.fullmatch(row["oid"]) or row["source"] != f"{repository}{browse}{revision}/{source_path}"):
        return None
    result = {key: row[key] for key in ("source", "oid", "revision", "status", "tree") if key in row}
    if filename != "README.md":
        result["path"] = path
    return result


def add_archived_origins(record, candidates):
    matches = [row for row in candidates if row["name"] == record["name"]]
    if matches:
        record["archived_origins"] = [
            row for row in matches
            if row["relationship"] != "shared_registered_publisher_history"
            or (record["registrations"] and source_key(row["primary_repository"]) == source_key(record["repository"]))
        ]


def retain_discovered_publishers(record, claims, exclusions, declarations, reviews):
    _, _, origins, filtered = resolve_discovery(claims, exclusions)
    if not origins:
        return
    approved = {(project_location(origin), origin["name"], origin["revision"], origin["module_blob"], origin["feed"])
                for origin in origins}
    by_location = defaultdict(list)
    for feed, claim in claims:
        location = project_location(claim)
        if (location, claim["name"], project_revision(claim), claim.get("module_oid"), feed) in approved:
            by_location[location].append((feed, claim))
    observations = []
    for location, variants in sorted(by_location.items()):
        publisher, _, _, _ = resolve_discovery(variants, {})
        revision = project_revision(publisher)
        if not re.fullmatch(r"[a-f0-9]{40}", revision or ""):
            continue
        observation = publisher_project(publisher, declarations)
        observation["registrations"] = []
        add_description(observation, reviews)
        same_package = (location == project_location(record) and
                        (publisher["uuid"], publisher["name"]) == (record["uuid"], record["name"]))
        forge_origin = source_key((record.get("forge") or {}).get("url"))
        current = same_package and forge_origin in ("", location[0]) and project_revision(record) in (None, revision)
        fields = ("readme", "module_oid", "project", "project_blob", "project_declarations", "forge")
        observations.append({key: observation[key] for key in
                             (*fields, "uuid", "name", "repository", "subdir", "description_evidence")
                             if observation.get(key) is not None} |
                            {"revision": revision, "scope": "current_publisher" if current else "discovery_origin"})
        if current:
            record.update({key: observation[key] for key in fields if key != "forge" and observation.get(key) is not None
                           and record.get(key) is None})
            forge = {**observation["forge"], **(record.get("forge") or {})}
            forge["defaultBranchRef"] = observation["forge"]["defaultBranchRef"]
            record["forge"] = forge
    if observations:
        record["publisher_observations"] = observations
        record["publisher_discovery"] = {"claims": origins, "excluded_locations": filtered}


def matching_relationships(origins, reviews):
    observed = {(source_key(row["repository"]), row["subdir"], row["name"], row["revision"]) for row in origins}
    def key(claim):
        return (source_key(claim["repository"]), claim["subdir"], claim["name"], claim["revision"])

    return [review for review in reviews if (
        {key(claim) for claim in review["locations"]} == observed if "locations" in review else
        {key(review[role]) for role in ("ancestor", "descendant")} <= observed)]


def exact_fixture(record, root, proof):
    revision = proof["revision"]
    return (
        root and project_revision(root) == project_revision(record) == revision
        and root["name"] == proof["root"]["name"]
        and root.get("module_oid") == proof["root"]["module_blob"]
        and record.get("module_oid") == proof["module_blob"]
        and (root.get("project_blob") or proof["root"]["project_blob"]) == proof["root"]["project_blob"]
        and (record.get("project_blob") or proof["project_blob"]) == proof["project_blob"]
        and any(row["path"] == "test/runtests.jl" and re.fullmatch(r"[a-f0-9]{40}", row["blob"])
                for row in proof["test_harness"])
    )


def reviewed_scope_matches(record, proof):
    # Older discovery feeds omit the Project blob. The reviewed Project is
    # still pinned by its immutable commit, scoped path and named module.
    project_blob = proof.get("project_blob", "")
    declaration = record.get("project_declarations") or {}
    return (
        re.fullmatch(r"[a-f0-9]{40}", project_blob)
        and proof["revision"] == project_revision(record)
        and proof["module_blob"] == record.get("module_oid")
        and record.get("project_blob", declaration.get("project_blob", project_blob)) == project_blob
    )


def resolve_discovery(claims, exclusions):
    claims = tuple(claims)
    locations = defaultdict(list)
    filtered = {}
    roots = defaultdict(list)
    for _, row in claims:
        if not row["subdir"]:
            roots[project_location(row)[0], project_revision(row)].append(row)
    for feed, record in claims:
        location = project_location(record)
        fixture = exclusions.get((record["uuid"], location, record["name"]))
        reviewed_fixture = False
        if fixture and fixture.get("status") == "new_uuid_scope_review":
            reviewed_fixture = reviewed_scope_matches(record, fixture)
            if not reviewed_fixture and record.get("module_oid") is None:
                # A metadata feed can omit the module supplied by a verified claim
                # for the same immutable publisher project.
                reviewed_fixture = (reviewed_scope_matches({**record, "module_oid": fixture["module_blob"]}, fixture)
                                    and any(project_location(other) == location
                                            and (other["uuid"], other["name"]) == (record["uuid"], record["name"])
                                            and reviewed_scope_matches(other, fixture) for _, other in claims))
        if fixture and (
            reviewed_fixture if fixture.get("status") == "new_uuid_scope_review" else
            any(exact_fixture(record, root, fixture) for root in roots[location[0], fixture["revision"]])
            if "root" in fixture else
            fixture["revision"] == project_revision(record) or fixture["module_blob"] == record.get("module_oid")
        ):
            filtered[location] = fixture
        else:
            locations[location].append((feed, record))
    sources = []
    selected = None
    for _, variants in sorted(locations.items()):
        rechecked = any(claim.get("publisher_head_rechecked") for _, claim in variants)
        _, record = max(variants, key=lambda pair: (
            (pair[1].get("forge") or {}).get("pushedAt") or "",
            ((pair[1].get("project_declarations") or {}).get("observed_at") or "") if rechecked else "",
            bool(pair[1].get("module_oid")), project_revision(pair[1]) or "", pair[0], json.dumps(pair[1], sort_keys=True)))
        selected = selected or record
        origins = sorted({(project_revision(row) or "", row["name"], row.get("module_oid") or "", feed)
                          for feed, row in variants})
        sources.extend(dict(repository=record["repository"], subdir=record["subdir"], name=name,
                            revision=revision or None, module_blob=blob or None, feed=feed)
                       for revision, name, blob, feed in origins)
    return selected, len(locations), sources, list(filtered.values())


def matching_claim_readmes(claims, origins):
    def key(record, revision):
        return (*project_location(record), record["name"], revision)

    keys = {key(row, row["revision"]) for row in origins}
    verified = [row for row in origins if row["module_blob"]]
    # Metadata-only rows can repeat the same immutable claim. Each distinct
    # location, name, and revision still needs its own module proof.
    if {key(row, row["revision"]) for row in verified} != keys:
        return None
    identities = {(row["name"], row["module_blob"]) for row in verified}
    if len(identities) != 1:
        return None
    _, module = next(iter(identities))
    if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", module or ""):
        return None
    object_hash = sha256 if len(module) == 64 else sha1
    oid_pattern = re.compile(r"[a-f0-9]{%d}" % len(module))
    readmes = {}
    for _, row in claims:
        revision = project_revision(row)
        locator = key(row, revision)
        raw = (row.get("forge") or {}).get("readme") or {}
        text = raw.get("text")
        if (locator not in keys or row.get("module_oid") not in (None, module)
                or row["subdir"] or not isinstance(text, str) or not text
                or not oid_pattern.fullmatch(revision or "")
                or not project_location(row)[0].startswith("https://github.com/")):
            continue
        data = text.encode("utf-8")
        blob = object_hash(f"blob {len(data)}\0".encode() + data).hexdigest()
        if len(data) > 150_000 or blob != raw.get("oid"):
            continue
        filename = raw.get("path", "README.md")
        if not isinstance(filename, str) or not re.fullmatch(r"readme\.md", filename, re.I | re.ASCII):
            continue
        proof = (blob, f'{row["repository"].rstrip("/").removesuffix(".git")}/blob/{revision}/{filename}')
        readmes.setdefault(locator, set()).add(proof)
    if readmes.keys() != keys:
        return None
    proofs = set().union(*readmes.values())
    blobs = {blob for blob, _ in proofs}
    if len(blobs) == 1:
        return {"module_blob": module, "readme_blob": blobs.pop(), "readmes": sorted({url for _, url in proofs})}


def add_shared_purpose(record, shared, review):
    if not review or review["name"] != record["name"]:
        return
    sources = [entry["url"] for entry in review["all_public_locators"]]
    lines = review["lines"]
    expected = sorted(f"{url}#L{lines[0]}-L{lines[-1]}" for url in shared["readmes"])
    if (sorted(sources) != expected or review["readme_blob"] != shared["readme_blob"]
            or review["module_blob"] != shared["module_blob"]):
        return
    evidence = {"method": "reviewed_shared_readme", "sources": sources, "lines": lines,
                "blob": shared["readme_blob"], "module_blob": shared["module_blob"],
                "scope": review["evidence_scope"]}
    record["description_evidence"] = {**evidence, "excerpt": review["description"]}
    record["labels"] = [{**label, **evidence, "confidence": "high"} for label in review["labels"]]
    record["review"] = {"state": "reviewed", **evidence}


def reviewed_descendant(claims, origins, relationships):
    # A new location or revision reopens review instead of inheriting this selection.
    for relation in relationships:
        if relation.get("selection") == "reviewed_primary_origin":
            scoped = {(*project_location(row), row["revision"]): row for row in relation["locations"] if "module_blob" in row}
            if any(
                row.get("module_oid") not in (None, proof["module_blob"])
                or row.get("project_blob") not in (None, proof["project_blob"])
                for _, row in claims if (proof := scoped.get((*project_location(row), project_revision(row))))
            ):
                continue
            primary = relation["primary"]
            matching = [row for _, row in claims if project_location(row) == project_location(primary)
                        and project_revision(row) == primary["revision"] and row["name"] == primary["name"]]
            verified = max(matching, key=lambda row: bool(row.get("module_oid")), default=None)
            if verified and all(row.get("module_oid") in (None, primary["module_blob"]) and
                                row.get("project_blob") in (None, relation["project_blob"]) and
                                (not scoped or ((row.get("forge") or {}).get("readme") or {}).get("oid")
                                 in (None, relation["readme_blob"])) for row in matching):
                return {**verified, "module_oid": primary["module_blob"]}, relation
        if relation.get("selection") != "reviewed_active_descendant":
            continue
        keys = {(project_location(relation[role]), relation[role]["revision"]) for role in ("ancestor", "descendant")}
        if {(project_location(row), row["revision"]) for row in origins} != keys:
            continue
        descendant = relation["descendant"]
        for _, row in claims:
            if project_location(row) == project_location(descendant) and project_revision(row) == descendant["revision"]:
                return {**row, "module_oid": descendant["module"]["blob"]}, relation
    return None, None


def stdlib_authorities():
    inventory, manual, anchors = (json.loads(path.read_text()) for path in STDLIB_INPUTS)
    version = inventory["julia_version"]
    if (anchors["julia"], anchors["julia_revision"]) != (version, inventory["julia_commit"]):
        raise ValueError("Manual anchors do not match the shipped Julia inventory")
    tag = f"https://github.com/JuliaLang/julia/blob/v{version}/"
    symbols = defaultdict(dict)
    for check in manual["checks"]:
        symbol = check["symbol"]
        symbols[check["name"]][symbol.lower()] = {
            "kind": "official_manual", "symbol": symbol, "source": check["links"][0],
            "links": check["links"], "julia_version": version, "observed_at": check.get("observed_at", manual["observed_at"]),
        }
        if check.get("documentation_sha256"):
            symbols[check["name"]][symbol.lower()]["documentation_sha256"] = check["documentation_sha256"]
    authorities = {}
    pages = {page["uuid"]: page for page in anchors["pages"]}
    for item in inventory["packages"]:
        uuid, name = item["uuid"], item["name"]
        repository = item["repository"].removesuffix(".git")
        source = f'{repository}/tree/{item["repo_revision"]}'
        if item["provenance_type"] == "julia_release_bundled_stdlib":
            source += "/" + item["source_file"].rsplit("/", 1)[0]
        if page := pages.get(uuid):
            bindings = defaultdict(list)
            variants = defaultdict(list)
            for anchor in page["anchors"] + page["extension_anchors"]:
                binding, _, signature = anchor.partition("-Tuple{")
                if anchor not in page["extension_anchors"] and not binding.startswith(name + "."):
                    raise ValueError(f"{name}: mismatched manual anchor {anchor}")
                bindings[binding].append({
                    "anchor": anchor, "url": page["url"] + "#" + quote(anchor, safe=".@!"),
                    "signature": "Tuple{" + signature if signature else None,
                })
            for binding, overloads in bindings.items():
                overloads.sort(key=lambda item: (item["signature"] is not None, item["anchor"]))
                record = {
                    "kind": "official_manual", "symbol": binding, "source": overloads[0]["url"],
                    "links": [item["url"] for item in overloads], "overloads": overloads,
                    "julia_version": version, "julia_revision": inventory["julia_commit"],
                    "shipped_version": item["shipped_version"], "documenting_uuid": uuid,
                    "source_scope": "verified_runtime_manual", "documentation_sha256": page["sha256"],
                    "observed_at": page["observed_at"],
                }
                if binding.startswith(name + "."):
                    record["owner_uuid"] = uuid
                else:
                    record["documented_extension"] = True
                variants[binding.lower()].append(record)
            for key, group in variants.items():
                symbols[name][key] = group[0] if len(group) == 1 else {**group[0], "case_variants": group}
        authorities[uuid] = {
            **item, "repository": repository, "source": source, "julia_version": version,
            "julia_commit": inventory["julia_commit"], "release_archive": inventory["source"],
            "release_archive_sha256": inventory["archive_sha256"], "release_declaration": tag + item["source_file"],
            "documentation": item.get("documentation", source), "symbols": symbols[name],
        }
    return authorities


def apply_stdlib(record, authority, copies):
    registration_fields = ("repository", "subdir", "project", "forge", "readme",
                           "description_evidence", "publications", "community_links", "labels", "review")
    prior = {key: record.pop(key) for key in registration_fields if key in record}
    if record["registrations"]:
        record["registry_origin"] = prior
    record.update(name=authority["name"], repository=authority["repository"], subdir=None,
                  stdlib=authority, discovery_copies=copies)
    return record


def add_description(record, reviews, archives=None, store=None, purpose=()):
    if record.get("subdir") and record.get("forge"):
        record["forge"] = {**record["forge"], "description_scope": "repository"}
    for evidence in reversed(reviews.get(record["uuid"], [])):
        apply_description(record, evidence)
        if record.get("description_evidence"):
            break
    if not record.get("description_evidence") and archives and store:
        purpose_summaries = [dict(row, excerpt=row["summary"]) for row in purpose if row.get("summary")]
        recover_description(record, [*purpose_summaries, *reviews.get(record["uuid"], ())], archives, store)


def recover_description(record, reviews, archives, store):
    """Recheck a past review against the selected archive before carrying its wording."""
    selected = selected_registration(record)
    if not selected or record.get("stdlib"):
        return
    uuid, name, version = record["uuid"], record["name"], record["latest_version"]
    registry = selected["registry"]["uuid"]
    tree = selected["versions"][version]["git-tree-sha1"]
    prior = next((row for row in reversed(reviews)
                  if (row.get("method") == "reviewed_exact_release_self_description" or row.get("summary"))
                  and row.get("name") == name and row.get("uuid", uuid) == uuid
                  and row["registry"] == registry and row["version"] != version
                  and attributable_release(record, row, latest_only=False)
                  and HEX40.fullmatch(row.get("blob") or "")), None)
    if not prior:
        return
    record["description_review_status"] = {
        "state": "earlier_release_only", "selected_version": version, "selected_tree": tree, "review": prior,
    }
    receipt = next((row for row in archives if release_coordinate(row) == (registry, version, tree)
                    and row["status"] == "verified_exact_tree"), None)
    if not receipt or not attributable_release(record, receipt):
        return
    path = receipt_archive_path(store, receipt)
    checksum = receipt["archive_sha256"]
    project = exact_archive_project((path, checksum), tree, receipt_limit(receipt)) if path else None
    if not project or (project["uuid"], project["name"], project["project_version"]) != (uuid, name, version):
        return
    with open_archive(path.read_bytes()) as files:
        member = next((member for member in files if member.isfile()
                       and member.name.removeprefix("./") == prior["path"] and member.size <= 150_000), None)
        if not member:
            return
        body = files.extractfile(member).read()
    if git_object(b"blob", body).hex() != prior["blob"]:
        return
    original = prior.get("original_review", prior)
    fields = {key: receipt[key] for key in ("archive_sha256", "source", "observed_at") if key in receipt}
    unchanged_review = {key: prior[key] for key in ("name", "path", "lines", "blob", "excerpt", "registry")}
    apply_description(record, {**unchanged_review, **fields, "uuid": uuid, "tree": tree, "version": version,
                               "method": "reviewed_exact_release_self_description",
                               "project_blob": project["project_blob"], "sha256": sha256(body).hexdigest(),
                               "original_review": original, "source_recheck": "identical_git_blob"})
    if record.get("description_evidence"):
        record["description_review_status"]["state"] = "current_identical_blob"


def current_bare_editorial(record, evidence, selected):
    return (selected and evidence["name"] == record["name"] and evidence["uuid"] == record["uuid"]
            and evidence["registry"] == selected["registry"]["uuid"]
            and source_key(evidence["repository"]) == source_key(selected["repository"])
            and evidence["subdir"] == selected.get("subdir")
            and attributable_release(record, evidence))


def apply_description(record, evidence):
    description = ((record.get("forge") or {}).get("description") or "").strip()
    if not evidence or record.get("description_evidence") or (not record.get("subdir") and description not in {"", "-", "—", evidence.get("supersedes")}):
        return
    readme = record.get("readme") or {}
    if "tree" in evidence:
        current = ("name" not in evidence or evidence["name"] == record["name"]) and attributable_release(record, evidence)
        if evidence.get("method") in {"reviewed_exact_release_self_description", "reviewed_legacy_release_self_description"}:
            selected = selected_registration(record)
            current = current and selected and evidence["registry"] == selected["registry"]["uuid"]
        if evidence.get("review_scope") == "exact_registered_release_publisher_bare_tree":
            current = current_bare_editorial(record, evidence, selected_registration(record))
    elif evidence.get("method") in {"reviewed_package_documentation", "reviewed_project_self_description",
                                    "reviewed_package_module_description"}:
        repository, subdir = project_location(record)
        commit = project_revision(record)
        path = evidence["path"]
        prefix = subdir + "/" if subdir else ""
        browse = "/-/blob/" if repository.startswith("https://gitlab.com/") or EMSE.fullmatch(record["repository"] or "") else "/blob/"
        project = evidence["method"] == "reviewed_project_self_description"
        module = evidence["method"] == "reviewed_package_module_description"
        parent_docs = evidence.get("source_scope") == "verified_parent_package_documentation"
        if module and CODEBERG.fullmatch(repository):
            browse = "/src/commit/"
        origin, marker, locator = evidence["source"].partition(browse)
        allowed = {"Project.toml", "JuliaProject.toml"} if project else {"docs/src/index.md", "docs/index.md"}
        if module:
            allowed = {f"src/{record['name']}.jl"}
        allowed_path = path.startswith(prefix) and path.removeprefix(prefix) in allowed
        if parent_docs:
            allowed_path = (evidence["method"] == "reviewed_package_documentation"
                            and bool(subdir) and path == "README.md"
                            and not record["registrations"] and not record.get("stdlib")
                            and record.get("status") == "verified" and not record.get("source_authority")
                            and evidence.get("uuid") == record["uuid"]
                            and re.fullmatch(r"[a-f0-9]{40}", evidence.get("project_blob", ""))
                            and evidence["project_blob"] == record.get("project_blob")
                            and re.fullmatch(r"[a-f0-9]{40}", evidence.get("module_blob", ""))
                            and evidence["module_blob"] == record.get("module_oid"))
        current = (
            evidence["name"] == record["name"] and project_location(evidence) == (repository, subdir)
            and commit == evidence["commit"] and re.fullmatch(r"[a-f0-9]{40}", commit or "")
            and re.fullmatch(r"[a-f0-9]{40}", evidence["blob"])
            and allowed_path
            and marker and source_key(origin) == repository and locator == f"{commit}/{quote(path, safe='/')}"
            and (not project or (not record.get("stdlib") and
                                 record.get("module_oid") == evidence["module_blob"]))
            and (not module or (
                not record["registrations"] and not record.get("stdlib") and evidence["uuid"] == record["uuid"]
                and re.fullmatch(r"[a-f0-9]{40}", evidence["project_blob"])
                and (record.get("project_blob") or (record.get("project_declarations") or {}).get("project_blob"))
                == evidence["project_blob"]
                and record.get("module_oid") == evidence["blob"]
                and (record.get("project") or {}).get("version") == evidence["version"]
                and re.fullmatch(r"[a-f0-9]{64}", evidence["sha256"])
            ))
        )
    elif evidence.get("method") == "reviewed_publisher_readme_description":
        subdir = record.get("subdir")
        prefix = subdir + "/" if subdir else ""
        path = readme.get("path") or prefix + "README.md"
        declaration = record.get("project_declarations") or {}
        root_identity = (
            evidence.get("scope") == "exact_current_publisher_commit_for_verified_unregistered_package"
            and not record.get("source_authority")
            and re.fullmatch(r"[a-f0-9]{40}", evidence.get("project_blob", ""))
            and evidence["project_blob"] == (record.get("project_blob") or declaration.get("project_blob"))
            and evidence.get("version") == (record.get("project") or {}).get("version")
        )
        current = (
            not record["registrations"] and not record.get("stdlib") and record.get("status") == "verified"
            and evidence["uuid"] == record["uuid"] and evidence["name"] == record["name"]
            and project_location(evidence) == project_location(record) and (subdir or root_identity)
            and project_revision(record) == readme.get("revision") == evidence["commit"]
            and re.fullmatch(r"[a-f0-9]{40}", evidence["commit"])
            and (record.get("module_oid") or (not subdir and declaration.get("module", {}).get("blob"))) == evidence["module_oid"]
            and evidence["path"] == path and re.fullmatch(re.escape(prefix) + r"(?i:readme\.md)", path, re.ASCII)
            and evidence["source"] == readme.get("source")
            and evidence["blob"] == evidence["revision"] == readme.get("oid")
        )
    elif evidence.get("method") == "declared_generated_gap_wrapper":
        wrapped = evidence["wrapped_project"]
        repository, subdir = project_location(record)
        name = record["name"]
        commit = evidence["commit"]
        current = (
            not record["registrations"] and repository == "https://github.com/oscar-system/gap_pkg"
            and name == subdir == evidence["name"] and name.lower() == f"gap_pkg_{wrapped.lower()}"
            and re.fullmatch(r"[a-f0-9]{40}", commit) and evidence["path"] == f"{subdir}/README.md"
            and evidence["source"] == f"https://github.com/oscar-system/GAP_pkg/blob/{commit}/{subdir}/README.md"
            and evidence["source"] == readme.get("source") and evidence["revision"] == readme.get("oid")
            and evidence.get("version") == record.get("project", {}).get("version")
        )
    elif evidence.get("method") == "reviewed_readme_excerpt":
        evidence = reviewed_current_readme(record, evidence)
        current = bool(evidence)
    else:
        current = evidence["revision"] == readme.get("oid") and evidence["source"] == readme.get("source")
    if current:
        record["description_evidence"] = evidence


def by_uuid(path):
    rows = defaultdict(list)
    with path.open() as stream:
        for line in stream:
            row = json.loads(line)
            rows[row.pop("uuid")].append(row)
    return rows


def add_documentation(record, documentation, observed=None):
    readme = record.get("readme") or {}
    matches = []
    for row in (*documentation, *([observed] if observed else [])):
        if row is observed and any(item["role"] == "manual" for item in matches):
            continue
        target = urlsplit(row["url"])
        if target.scheme != "https" or not target.hostname or target.username is not None:
            continue
        if row.get("publication_scope") == "observed_upstream_manual":
            if record.get("readme_source_conflict"):
                continue
            if row["name"] != record["name"] or project_location(row) != project_location(record):
                continue
        if row.get("publication_scope") in {"observed_publisher_inventory", "observed_release_manual_link"}:
            source = (f"urn:git:tree:{row['tree']}" if row["publication_scope"] == "observed_release_manual_link"
                      else f"https://storage.julialang.net/package/{record['uuid']}/{row['tree']}")
            if (row["name"] != record["name"] or not attributable_release(record, row)
                    or row["source"] != source):
                continue
        elif "package_revision" in row:
            # Reviewed subproject declaration and docs are pinned to the same current Git commit.
            if row["package_revision"] != project_revision(record):
                continue
        elif (row["source"], row["revision"]) != (readme.get("source"), readme.get("oid")):
            continue
        present = next((index for index, item in enumerate(matches) if item["url"].rstrip("/") == row["url"].rstrip("/")), None)
        if present is None:
            matches.append(row)
        elif row.get("publication_scope") == "observed_publisher_inventory":
            matches[present] = {**row, "other_attribution": matches[present]}
    if matches:
        record["documentation_evidence"] = matches


def publication_locator(source, root):
    if not isinstance(source, str) or not source.startswith("/"):
        return source
    if not root or root == Path("/") or ".." in Path(source).parts:
        raise ValueError("invalid local evidence path")
    return str(Path(source).relative_to(root))


def publication_record(record, root):
    """Make review locators relative to the data root without editing cached judgments."""
    result = dict(record)
    if "source" in record:
        result["source"] = publication_locator(record["source"], root)
    if attempts := record.get("attempts"):
        result["attempts"] = {publication_locator(k, root): v for k, v in attempts.items()}
        if len(result["attempts"]) != len(attempts):
            raise ValueError("duplicate review attempt after removing data root")
    for key in ("review", "prior_taxonomy_finding", "registry_origin"):
        if record.get(key):
            result[key] = publication_record(record[key], root)
    if record.get("labels"):
        result["labels"] = [publication_record(label, root) for label in record["labels"]]
    return result


def add_labels(record, review):
    record.update(review)
    readme = record.get("readme") or {}
    source = readme.get("source"), readme.get("oid")
    accepted = []
    conflict = record.get("readme_source_conflict")
    blocked_by_publisher = False
    for label in record.get("labels", []):
        if label["method"] == "readme_review":
            source_url = label.get("source") or ""
            origin, _, suffix = source_url.replace("/-/blob/", "/blob/", 1).partition("/blob/")
            repository, subdir = project_location(record)
            _, _, path = suffix.partition("/")
            if source_key(origin) != repository or (subdir and not path.startswith(subdir + "/")):
                continue
        if conflict:
            publisher = conflict["publisher_readme"]
            if label.get("revision") in (publisher["commit"], publisher["blob"]) or (
                    isinstance(label.get("source"), str) and label["source"].startswith(publisher["source"] + "#")):
                blocked_by_publisher = True
                continue
        if label["method"] == "registry_structure" and label["subcategory"] == "Binary artifacts":
            continue
        if label["method"] in {"reviewed_package_purpose_1377h", "reviewed_package_purpose_1377q",
                               "reviewed_package_purpose_1377w", "reviewed_package_purpose_1377zl"} and (label["source"], label["revision"]) != source:
            continue
        if label["method"] == "reviewed_package_purpose_1377v" and (label["source"], label["revision"]) != source:
            origin, _, location = label["source"].partition("/blob/")
            revision = project_revision(record)
            if (not revision or source_key(origin) != source_key(record.get("repository"))
                    or location != f'{revision}/src/{record["name"]}.jl'):
                continue
        if label["method"] == "checked_upstream_archive_1377h":
            evidence = label["evidence"]
            if (evidence["wrapper_source"], evidence["wrapper_blob"]) != source or evidence["wrapper_version"] != record.get("latest_version"):
                continue
        accepted.append(label)
    if not any(label["subcategory"] == "Binary artifacts" for label in accepted) and (label := registry_label(record)):
        accepted.append(label)
    if accepted or "labels" in record:
        record["labels"] = accepted
    if blocked_by_publisher:
        add_unresolved_label_review(record, review)


def add_unresolved_label_review(record, review):
    if record.get("labels") or record.get("review"):
        return
    state = (review.get("review") or {}).get("state")
    if state in {"no_public_description", "insufficient_evidence"}:
        record["review"] = {"state": state}
    elif review.get("labels") or state in {"reviewed", "pending_taxonomy"}:
        record["review"] = {"state": "pending_source_resolution"}


def describe_binary_products(record, fields):
    if record.get("description_evidence") or ((record.get("forge") or {}).get("description") or "").strip():
        return
    selected = selected_registration(record)
    field = next((row for row in fields if selected and row["registry"] == selected["registry"]["uuid"]
                  and attributable_release(record, row)
                  and row.get("binary_artifacts", {}).get("common_products")), None)
    if not field:
        return
    products = field["binary_artifacts"]["common_products"]
    names = ", ".join(sorted({row["name"] for row in products})[:6])
    qualifier = " including" if len({row["name"] for row in products}) > 6 else ""
    record["description_evidence"] = {
        **{key: field[key] for key in ("tree", "version", "registry", "source")},
        "excerpt": f"Provides binary products{qualifier} {names}.",
        "method": "declared_jll_products", "products": products,
    }


def matches_release(record, evidence, *, latest_only=True, historical=False):
    if latest_only and evidence["version"] != record.get("latest_version"):
        return False
    registrations = record["registrations"]
    if historical:
        registrations = registrations + record.get("historical_registrations", [])
    for registration in registrations:
        release = registration.get("versions", {}).get(evidence["version"], {})
        if (registration["registry"]["uuid"] == evidence["registry"]
                and release.get("git-tree-sha1") == evidence["tree"] and (historical or not release.get("yanked"))):
            return True
    return False


def attributable_release(record, row, *, latest_only=True):
    return matches_release(record, row, latest_only=latest_only) and all(
        release_coordinate(conflict) != release_coordinate(row) for conflict in record.get("release_identity_conflicts", ())
    )


def add_release_identity_conflicts(record, reviewed, old_review, fields):
    old = (old_review or {}).get("release_project_conflict")
    conflicts = {}
    if old:
        conflicts[old["registry"], old["release"], old["tree"]] = {
            "registry": old["registry"], "version": old["release"], "tree": old["tree"],
            "uuid": record["uuid"], "status": "different_declared_uuid",
            "declared_uuid": old["project_uuid"], "declared_name": old.get("project_name"),
        }
    for field in fields:
        identity = field.get("project_identity", {})
        if identity.get("status") == "different_declared_uuid":
            conflicts[release_coordinate(field)] = reviewed_project_conflict({**field, **identity})
    for row in reviewed:
        conflicts[release_coordinate(row)] = row
    exact = [row for row in conflicts.values() if matches_release(record, row, latest_only=False, historical=True)]
    if exact:
        record["release_identity_conflicts"] = exact


def add_publisher_alias(record, reviews, *, observed_forge=None, observed_readme=None):
    for row in reviews:
        project = row["publisher_project"]
        repository, commit = row["source_repository"], row["commit"]
        readme = record.get("readme") or observed_readme or {}
        if (row["registered_name"] == record["name"] and row["publisher_name"] != record["name"]
                and not record["subdir"] and GITHUB.fullmatch(repository) and HEX40.fullmatch(commit)
                and project["uuid"] == record["uuid"] and project["name"] == row["publisher_name"]
                and project["path"] in PROJECT_FILES and HEX40.fullmatch(project["blob"])
                and project["source"] == f'{repository}/blob/{commit}/{project["path"]}'
                and (readme.get("source"), readme.get("oid"), readme.get("revision"))
                == (row["publisher_readme"]["source"], row["publisher_readme"]["blob"], commit)):
            record["publisher_alias"] = {"name": project["name"], "project": project,
                                         "commit": commit, "readme": row["publisher_readme"]}
            if observed_forge and matching_metadata(github_repo(repository), observed_forge):
                record["forge"], record["readme"] = observed_forge, readme
            return



def apply_readme_source_review(record, review, reviewed_bodies, *, observed_readme=None):
    """Treat the publisher checkout and the older registry identity as separate observations."""
    if not review or record["name"] != review["name"] or project_location(record) != project_location(review["catalog_scope"]):
        return False
    current = record.get("readme") or observed_readme or {}
    publisher = review["publisher_readme"]
    project = review["publisher_project"]
    if (project["uuid"] == record["uuid"] or
            (current.get("source"), current.get("revision"), current.get("oid")) !=
            (publisher["source"], publisher["commit"], publisher["blob"])):
        return False

    record.pop("readme", None)
    # The forge lookup describes the observed checkout, which declares another identity.
    record["forge"] = {}
    observation = {"status": "different_publisher_uuid", "catalog_scope": review["catalog_scope"],
                   "publisher_readme": publisher, "publisher_project": project,
                   "readme_disposition": "suppressed"}
    record["readme_source_conflict"] = observation

    archive_project = review.get("release_project_conflict")
    if archive_project and matches_release(record, dict(archive_project, version=archive_project["release"])):
        observation["release_project_conflict"] = archive_project
    replacement = review.get("release_readme")
    if replacement and attributable_release(record, replacement):
        selected = selected_registration(record)
        if selected["registry"]["uuid"] == replacement["registry"]:
            filename = f'{record["uuid"]}-{replacement["registry"]}-{replacement["tree"]}.json'
            if reviewed_bodies.get(filename) == review["release_readme_sha256"]:
                record["readme"] = replacement
                observation.update(readme_disposition="checked_release", release_identity=review["release_identity"])
    return True

def selected_registration(record):
    version = record.get("latest_version")
    registrations = [entry for entry in record["registrations"] if version in entry["versions"] and
                     not entry["versions"][version].get("yanked")]
    return next((entry for entry in registrations if entry["registry"]["uuid"] == GENERAL),
                next(iter(registrations), None))


def add_legacy_binary(record, decisions):
    pair = {"category": "Developer tools", "subcategory": "Binary artifacts"}
    if any(all(label[key] == value for key, value in pair.items()) for label in record.get("labels", [])):
        return
    selected = selected_registration(record)
    if not selected or not record["name"].endswith("_jll"):
        return
    for row in decisions:
        if (row["name"] == record["name"] and row["verified_scope"] == "declared_legacy_binary_artifact_wrapper"
                and row["registry"] == selected["registry"]["uuid"] and matches_release(record, row)):
            record.setdefault("labels", []).append({**pair, "confidence": "high",
                "method": "reviewed_legacy_binary_wrapper", "source": row["source"], "revision": row["tree"],
                "evidence": row})
            break


def add_release_purpose(record, decisions):
    if not decisions:
        return
    labels = list(record.get("labels", []))
    pairs = {(label["category"], label["subcategory"]) for label in labels
             if label.get("method") != "declared_purpose_rule"}
    selected = selected_registration(record)
    if not selected:
        return
    decisions = sorted(decisions, key=lambda row: row["version"] != record.get("latest_version"))
    for decision in decisions:
        if decision["registry"] != selected["registry"]["uuid"] or not attributable_release(record, decision, latest_only=False):
            continue
        if (decision.get("review_scope") == "exact_registered_release_publisher_bare_tree"
                and not current_bare_editorial(record, decision, selected)):
            continue
        current = decision["version"] == record["latest_version"]
        # A reviewed purpose can still describe the package when its scoped README is unchanged.
        if not current and (decision.get("name") != record.get("name") or decision.get("path") != "README.md" or
                not HEX40.fullmatch(decision.get("blob") or "") or
                decision["blob"] != (record.get("readme") or {}).get("oid")):
            continue
        if "authority" in decision:
            wrapped_software_authority(decision)
        if current and not any(subcategory != "Binary artifacts" for _, subcategory in pairs):
            record["review"] = {**decision, "state": "reviewed" if decision["labels"] else "insufficient_evidence"}
        for label in decision["labels"]:
            pair = label["category"], label["subcategory"]
            if pair not in pairs or "authority" in decision:
                labels.append({**label, "confidence": "high", "method": "reviewed_release_purpose",
                               "source": decision["source"], "revision": decision["tree"], "evidence": decision})
                pairs.add(pair)
        record["labels"] = labels
        summary = decision.get("summary")
        forge_description = ((record.get("forge") or {}).get("description") or "").strip()
        if (current and summary and not record.get("description_evidence")
                and (record.get("subdir") or record.get("readme_source_conflict") or not forge_description)):
            record["description_evidence"] = {key: decision[key] for key in ("tree", "version", "registry", "source", "path", "blob", "lines")}
            record["description_evidence"]["excerpt"] = summary


def release_observations(directory):
    observations = {}
    if directory:
        for path in sorted(directory.glob("*.json")):
            row = json.loads(path.read_text())
            observations.setdefault(row["uuid"], []).append(row)
    return observations


def exact_archive_observations(directory):
    results = release_observations(directory)
    if not directory:
        return results
    fields = ("registry", "version", "tree", "source", "observed_at", "source_observed_at",
              "status", "archive_sha256", "archive_bytes", "archive_codec", "archive_tar_bytes", "acquisition", "package_server_outcome",
              "swhid", "staged_archive_sha256", "package_server_observation", "publisher_scope", "custody_bound",
              "mirror_error", "mirror_outcome", "next_retry_at", "retry_exhausted")
    return {
        uuid: [{key: row[key] for key in fields if key in row} for row in receipts
               if row["status"] in ARCHIVE_LIMIT_OUTCOMES | {"http_404"} or
               (row["status"] == "verified_exact_tree" and receipt_archive_path(directory.parent, row))]
        for uuid, receipts in results.items()
    }


def add_recovered_registry_source(record, recovered):
    if not recovered:
        return
    registration = next((row for row in record["registrations"]
                         if row["registry"]["uuid"] == recovered["registry"] and not row["repository"]
                         and row["subdir"] == recovered["subdir"]
                         and row["registry"]["sha256"] == recovered["registry_archive_sha256"]), None)
    if not registration:
        return
    exact = recovered["status"] == "exact_tree_uuid_matched" and matches_release(record, recovered, latest_only=False)
    if exact:
        if not record["repository"]:
            record["repository"] = recovered["repository"]
        record.setdefault("release_observations", []).append(recovered)
    elif recovered["status"] == "current_project_uuid_matched":
        record["current_source_identity"] = recovered


def restore_reviewed_origin(record, reviews):
    for index, registration in enumerate(record["registrations"]):
        if not (proof := verified_public_origin(registration, reviews)):
            continue
        registration["verified_public_origin"] = proof
        if index == 0 and not (record.get("repository") or "").startswith("https://"):
            record["repository"] = proof["repository"]
            record["current_source_identity"] = proof


def add_example(record, examples):
    for evidence in examples.get(record["uuid"], ()):
        if attributable_release(record, evidence):
            record["documented_example"] = evidence
        elif attributable_release(record, evidence, latest_only=False):
            record.setdefault("historical_documented_examples", []).append(evidence)


def add_shipped_review(record, authority, reviews, example_receipt, example_source):
    review = next((row for row in reviews
                   if row["name"] == authority["name"] and row["version"] == authority["shipped_version"]
                   and row["revision"] == authority["repo_revision"] and row["project_sha256"] == authority["project_sha256"]
                   and row["julia_version"] == authority["julia_version"]), None)
    if not review:
        return
    evidence = {key: review[key] for key in ("source", "path", "lines", "revision", "julia_version",
                                            "module_blob", "project_sha256", "documentation_sha256") if key in review}
    record["description_evidence"] = {**evidence, "excerpt": review["description"], "method": "reviewed_shipped_purpose"}
    labels = record.setdefault("labels", [])
    for pair in review["labels"]:
        proof = {**pair, **evidence, "confidence": "high", "method": "reviewed_shipped_purpose"}
        if proof not in labels:
            labels.append(proof)
    if example_receipt["julia"] != authority["julia_version"] or example_receipt["julia_runtime_commit"] != authority["julia_commit"]:
        return
    ranges = ((6, 12), (14, 19), (21, 28))
    for example, (first, last) in zip(example_receipt["examples"], ranges, strict=True):
        if example["uuid"] != record["uuid"] or example["module_blob"] != review["module_blob"]:
            continue
        record["documented_example"] = {
            "scope": "shipped_runtime", "name": example["name"], "version": authority["julia_version"],
            "source": example["manual"], "path": STDLIB_EXAMPLE_INPUTS[1].name, "lines": [first, last],
            "code": "\n".join(example_source[:4] + [""] + example_source[first - 1:last]),
            "expected": json.dumps(example["observed_result"]), "module_blob": example["module_blob"],
            "search_text": f'{example["name"]} {record["name"]}',
            "observation": {key: value for key, value in example_receipt.items() if key != "examples"},
        }


def add_tar_roundtrip(record, authority, example, code):
    if (record["uuid"] != example["uuid"] or authority["shipped_version"] != example["tar"]
            or authority["julia_version"] != example["julia"] or authority["julia_commit"] != example["julia_runtime_commit"]
            or not any(label.get("module_blob") == example["module_blob"] for label in record.get("labels", []))):
        return
    record["documented_example"] = {
        "scope": "shipped_runtime", "name": "Round-trip a nested gzip archive",
        "search_text": "Tar gzip compressed nested archive round trip create extract files directory",
        "version": example["tar"], "source": example["manual"], "module_blob": example["module_blob"],
        "code": code.decode(), "expected": f'{example["archive_bytes"]} bytes. All names and file bytes match after extraction',
        "prerequisite": example["prerequisite"],
        "observation": {key: value for key, value in example.items() if key not in {"manual", "prerequisite"}},
    }


def add_community_links(record, community):
    rows = {}
    for index, link in enumerate(community.get(record["uuid"], [])):
        if source_key(link["repository"]) != source_key(record["repository"]):
            continue
        url = link["url"]
        topic = re.fullmatch(r"https://discourse\.julialang\.org/t/(?:(?P<slug>[\w-]+)/)?(?P<id>[0-9]+)/?", url)
        key = ("discourse_topic", topic["id"]) if topic else ("observation", index)
        prior = rows.get(key)
        if prior is None or (topic and topic["slug"] and re.fullmatch(
                r"https://discourse\.julialang\.org/t/[0-9]+/?", prior["url"])):
            rows[key] = link
    if rows:
        record["community_links"] = list(rows.values())


def add_download_observation(record, observation, counts, daily, trend=None, trend_counts=None):
    uuid = record["uuid"]
    if uuid not in counts:
        return
    result = {**observation, "successful_user_requests": counts[uuid]}
    if uuid in daily:
        result["daily_counts"] = daily[uuid]
    if trend_counts and uuid in trend_counts:
        recent, previous = trend_counts[uuid]
        result["trend"] = {**trend, "requests": recent, "previous_requests": previous, "increase": recent - previous}
    record["downloads"] = result


def downstream_references(path, registry, release_fields):
    if not path.is_file():
        return {}
    with path.open() as stream:
        references = {}
        for line in stream:
            row = json.loads(line)
            references.setdefault(row["uuid"], []).append(row)
    if not references:
        return {}

    downstream = {}
    with registry.open() as stream:
        for line in stream:
            record = json.loads(line)
            for observation in references.get(record["uuid"], ()):
                if not matches_release(record, observation, latest_only=False):
                    continue
                dependency = observation["dependency"]
                fields = next((entry for entry in release_fields.get(record["uuid"], ())
                               if all(entry[key] == observation[key] for key in ("registry", "version", "tree"))), {})
                project = fields.get("project", {})
                if project.get(dependency["scope"], {}).get(dependency["name"]) != dependency["uuid"]:
                    continue
                if project.get("compat", {}).get(dependency["name"]) != dependency["compat"]:
                    continue
                downstream.setdefault(dependency["uuid"], []).append(observation)
    return downstream


def add_execution_evidence(record, references, assertion, suite, fields):
    if assertion and assertion["status"] == "verified":
        dependency = assertion["dependency"]
        request = assertion["request"]
        source = assertion["test_source"]
        if (record["uuid"] == dependency["uuid"]
                and matches_release(record, dict(dependency, registry=request["registry_uuid"]), latest_only=False)
                and any(
                    reference["uuid"] == request["uuid"] and reference["registry"] == request["registry_uuid"]
                    and reference["version"] == request["version"] and reference["tree"] == request["tree"]
                    and reference["dependency"]["uuid"] == dependency["uuid"]
                    and reference["symbol"] == assertion["symbol"]
                    and (reference["path"], reference["line"], reference["blob"]) ==
                        (source["path"], source["assertion_line"], source["blob"])
                    for reference in references)):
            record["downstream_assertions"] = [assertion]
    if suite and record["uuid"] == suite["request"]["uuid"]:
        request, test = suite["request"], suite["test"]
        release = dict(request, registry=request["registry_uuid"])
        if (test["status"] == "verified" and matches_release(record, release, latest_only=False)
                and any(entry.get("archive_sha256") == request["archive_sha256"]
                        and release_coordinate(entry) == release_coordinate(release)
                        for entry in record.get("release_observations", ()))
                and any(release_coordinate(entry) == release_coordinate(release)
                        and entry.get("project", {}).get("blob") == request["project_blob"]
                        and entry.get("test_entry", {}).get("path") == test["test_entry"]["path"]
                        and ("blob" not in test["test_entry"] or entry["test_entry"].get("blob") == test["test_entry"]["blob"])
                        for entry in fields)):
            record["publisher_test_observations"] = [{
                **{key: release[key] for key in ("registry", "version", "tree")},
                "scope": "publisher_test_entrypoint",
                "status": test["status"],
                "receipt_sha256": suite["sha256"],
                "test_entry": test["test_entry"],
                "test_manifest_sha256": test.get("resolved_manifest_sha256"),
                **({"execution_environment": test["execution_environment"]} if "execution_environment" in test else {}),
            }]


def add_publisher_source_tests(record, receipt):
    if not receipt or record["registrations"] or record.get("stdlib") or record.get("source_authority", {}).get("status") == "unresolved":
        return
    description = record.get("description_evidence") or {}
    project = record.get("project") or {}
    if ((record["uuid"], record["name"], project_location(record), project_revision(record), project.get("version"),
         description.get("project_blob"), record.get("module_oid"), description.get("sha256")) ==
        (receipt["uuid"], receipt["name"], project_location(receipt), receipt["commit"], receipt["version"],
         receipt["project_blob"], receipt["module_blob"], receipt["module_sha256"])
            and all(key not in description or description[key] == receipt.get(coordinate)
                    for key, coordinate in (("publisher_tree", "tree"), ("archive_sha256", "archive_sha256")))):
        record["publisher_source_tests"] = receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("directories", type=Path, nargs="*")
    parser.add_argument("--github-metadata", type=Path)
    parser.add_argument("--github-readmes", type=Path)
    parser.add_argument("--release-readmes", type=Path)
    parser.add_argument("--reviewed-release-readmes", type=Path)
    parser.add_argument("--release-ci", type=Path)
    parser.add_argument("--release-fields", type=Path)
    parser.add_argument("--runtime-root", type=Path)
    parser.add_argument("--reviewed-root", type=Path)
    parser.add_argument("--advisory-feed", type=Path)
    parser.add_argument("--registry-generation")
    parser.add_argument("--release-receipts", type=Path)
    parser.add_argument("--downloads", type=Path)
    parser.add_argument("--pkgeval", type=Path)
    parser.add_argument("--previous-catalog", type=Path)
    parser.add_argument("--build-queue", type=Path)
    parser.add_argument("--build-results", type=Path)
    parser.add_argument("--labels", type=Path, action="append", default=[])
    parser.add_argument("--publication-links", type=Path)
    parser.add_argument("--fixture-tombstones", type=Path)
    parser.add_argument("--description-reviews", type=Path,
                        default=Path(__file__).resolve().parents[1] / "data/description_reviews.jsonl")
    parser.add_argument("--documented-examples", type=Path,
                        default=Path(__file__).resolve().parents[1] / "data/documented_examples.jsonl")
    parser.add_argument("--community-links", type=Path,
                        default=Path(__file__).resolve().parents[1] / "data/community_links.jsonl")
    parser.add_argument("--downstream-references", type=Path,
                        default=Path(__file__).resolve().parents[1] / "data/downstream_references.jsonl")
    args = parser.parse_args()
    known = set()
    counts = Counter()
    shared_reviews = {row["uuid"]: row for row in json.loads(SHARED_PURPOSE_REVIEWS.read_text())["records"]}
    authorities = stdlib_authorities()
    recovered_sources = {row["uuid"]: row for row in json.loads(RECOVERED_REGISTRY_SOURCES.read_text())}
    origin_reviews = reviewed_origins()
    registry_source_checks = {row["uuid"]: row for row in json.loads(REGISTRY_SOURCE_CHECKS.read_text())["cases"]}
    redirect_reviews = by_uuid(REGISTRY_REDIRECTS)
    partial_registry = json.loads(PARTIAL_REGISTRY.read_text())
    academic_registry = json.loads(ACADEMIC_REGISTRY.read_text())
    historical_observations = {row["uuid"]: {**row, **{key: partial_registry[key] for key in (
        "registry", "archive_sha256", "strict_status", "commit")}}
        for row in partial_registry["observations"] if row["repository"]}
    shipped = {}
    copies = defaultdict(dict)
    discoveries = defaultdict(list)
    tombstones = {}
    historical = {}
    excluded = fixture_registries()
    fixture_exclusions = {(row["uuid"], project_location(row), row["name"]): row
                          for row in json.loads(FIXTURE_EXCLUSIONS.read_text())["records"]}
    reviewed_projects = json.loads(PROJECT_SCOPE_REVIEWS.read_text())
    source_relationships = by_uuid(SOURCE_RELATIONSHIPS)
    source_history = by_uuid(REVIEWED_SOURCE_HISTORY)
    if ALTERNATE_SOURCE_HISTORY.is_file():
        for uuid, entries in by_uuid(ALTERNATE_SOURCE_HISTORY).items():
            source_history[uuid].extend(entries)
    for path in (PUBLISHER_MIGRATIONS, EDITORIAL_V / "publisher-evolution.jsonl"):
        if path.is_file():
            for uuid, entries in by_uuid(path).items():
                source_history[uuid].extend(entries)
    cross_runtime = json.loads(STABLE_RNG_RUNTIME.read_text())
    source_tests = defaultdict(list)
    for directory in (EDITORIAL_V, EDITORIAL_X):
        if (path := directory / "publisher-source-tests.jsonl").is_file():
            for uuid, entries in by_uuid(path).items():
                source_tests[uuid].extend(entries)
    newly_reviewed_topics = by_uuid(REVIEWED_LABELS)
    publisher_readmes = staged_rows(args.reviewed_root, "publisher_readmes") if args.reviewed_root else {}
    for row in reviewed_projects:
        if row["status"] in {"application_environment", "internal_test_infrastructure"}:
            fixture_exclusions[row["uuid"], project_location(row), row["name"]] = row["scope_review"]
    stdlib_projects, unregistered_projects = map(by_uuid, PROJECT_INPUTS)
    documentation = by_uuid(DOCUMENTATION_INPUT)
    if (path := EDITORIAL_V / "publisher-manuals.jsonl").is_file():
        for uuid, entries in by_uuid(path).items():
            documentation[uuid].extend(entries)
    for uuid, manuals in by_uuid(PUBLISHER_MANUALS).items():
        documentation[uuid].extend(manuals)
    manuals = observed_manuals(args.runtime_root) if args.runtime_root else {}
    citations = by_uuid(CITATION_INPUT)
    if (path := EDITORIAL_X / "citation-metadata.jsonl").is_file():
        for uuid, entries in by_uuid(path).items():
            citations[uuid].extend(entries)
    advisories = by_uuid(ADVISORY_INPUT)
    official = json.loads(args.advisory_feed.read_text()) if args.advisory_feed else {}
    official_packages = official.pop("packages", {})
    shipped_topics = by_uuid(STDLIB_LABEL_INPUT)
    shipped_reviews = by_uuid(STDLIB_PURPOSE)
    example_receipt = json.loads(STDLIB_EXAMPLE_INPUTS[0].read_text())
    example_source = STDLIB_EXAMPLE_INPUTS[1].read_bytes()
    tar_receipt = json.loads(TAR_EXAMPLE_INPUTS[0].read_text())
    tar_recipe = TAR_EXAMPLE_INPUTS[1].read_bytes()
    if sha256(tar_recipe).hexdigest() != tar_receipt["script_sha256"]:
        raise ValueError("Tar round-trip fixture differs from its receipt")
    if sha256(example_source).hexdigest() != example_receipt["script_sha256"]:
        raise ValueError("Shipped example source differs from execution receipt")
    example_lines = example_source.decode().splitlines()
    reviews = defaultdict(list)
    if args.description_reviews.is_file():
        with args.description_reviews.open() as stream:
            for line in stream:
                row = json.loads(line)
                reviews[row.pop("uuid")].append(row)
    for path in (EDITORIAL_V / "release-descriptions.jsonl", EDITORIAL_V / "publisher-descriptions.jsonl",
                 EDITORIAL_W / "release-descriptions.jsonl", EDITORIAL_W / "publisher-descriptions.jsonl",
                 EDITORIAL_X / "release-descriptions.jsonl", EDITORIAL_Y / "release-descriptions.jsonl",
                 EDITORIAL_Z / "release-descriptions.jsonl", EDITORIAL_Z / "publisher-descriptions.jsonl",
                 EDITORIAL_ZA / "release-descriptions.jsonl", EDITORIAL_ZA / "publisher-descriptions.jsonl",
                 EDITORIAL_ZB / "release-descriptions.jsonl", EDITORIAL_ZB / "publisher-descriptions.jsonl"):
        if path.is_file():
            for uuid, entries in by_uuid(path).items():
                if path.name == "publisher-descriptions.jsonl" and path.parent != EDITORIAL_V:
                    entries = [dict(entry, uuid=uuid) for entry in entries]
                reviews[uuid].extend(entries)
    reviewed_fields, reviewed_topics, reviewed_licenses, reviewed_release_purpose, legacy_binary = {}, {}, {}, {}, {}
    readme_locators, source_reviews = {}, {}
    reviewed_conflicts, matched_projects, publisher_aliases = {}, {}, {}
    release_topics = {}
    related_discoveries = {}
    archived_origins = {}
    if args.reviewed_root:
        reviewed_fields = staged_rows(args.reviewed_root, "fields")
        for uuid, entries in staged_rows(args.reviewed_root, "citation_metadata").items():
            citations[uuid].extend(entries)
        for uuid, entries in staged_rows(args.reviewed_root, "publisher_manuals").items():
            documentation[uuid].extend(entries)
        reviewed_topics = staged_rows(args.reviewed_root, "topics")
        reviewed_conflicts = {uuid: [reviewed_project_conflict(row) for row in rows]
                              for uuid, rows in staged_rows(args.reviewed_root, "release_identity_conflicts").items()}
        matched_projects = {uuid: [reviewed_bare_project(row) for row in rows]
                            for uuid, rows in staged_rows(args.reviewed_root, "matched_bare_projects").items()}
        publisher_aliases = staged_rows(args.reviewed_root, "publisher_aliases")
        for uuid, entries in staged_rows(args.reviewed_root, "publisher_lineage").items():
            source_history[uuid].extend(entries)
        for uuid, rows in staged_rows(args.reviewed_root, "discovery_projects").items():
            discoveries[uuid].extend(("reviewed_public_project", reviewed_discovery(row)) for row in rows)
        archived_origins = {uuid: [reviewed_archived_origin(row) for row in rows]
                            for uuid, rows in staged_rows(args.reviewed_root, "archived_origins").items()}
        related_discoveries = {uuid: [reviewed_discovery(row) for row in rows]
                               for uuid, rows in staged_rows(args.reviewed_root, "related_discovery_projects").items()}
        if all(path.is_file() for path in staged_paths(args.reviewed_root, "licenses")):
            reviewed_licenses = staged_rows(args.reviewed_root, "licenses")
        if all(path.is_file() for path in staged_paths(args.reviewed_root, "release_purpose")):
            reviewed_release_purpose = staged_rows(args.reviewed_root, "release_purpose")
        readme_locators = staged_rows(args.reviewed_root, "reviewed_readme_locators")
        source_reviews = staged_rows(args.reviewed_root, "release_source_reviews")
        for uuid, entries in staged_rows(args.reviewed_root, "descriptions").items():
            reviews[uuid] = entries + reviews[uuid]
        if all(path.is_file() for path in staged_paths(args.reviewed_root, "release_descriptions")):
            for uuid, entries in staged_rows(args.reviewed_root, "release_descriptions").items():
                reviews[uuid] = entries + reviews[uuid]
        if all(path.is_file() for path in staged_paths(args.reviewed_root, "local_topics")):
            for uuid, entries in staged_rows(args.reviewed_root, "local_topics").items():
                reviewed_topics[uuid].extend(entries)
        if all(path.is_file() for path in staged_paths(args.reviewed_root, "legacy_binary")):
            legacy_binary = staged_rows(args.reviewed_root, "legacy_binary")
        if SCOPE_MANIFEST.is_file():
            for uuid, entries in staged_rows(args.reviewed_root, "release_summaries").items():
                reviews[uuid] = entries + reviews[uuid]
            release_topics = staged_rows(args.reviewed_root, "release_topics")
            for entries in staged_rows(args.reviewed_root, "scope_reviews").values():
                for proof in entries:
                    fixture_exclusions[proof["uuid"], project_location(proof), proof["name"]] = proof
    examples = defaultdict(list)
    if args.documented_examples.is_file():
        with args.documented_examples.open() as stream:
            for line in stream:
                row = json.loads(line)
                examples[row.pop("uuid")].append(row)
    community = {}
    if args.community_links.is_file():
        with args.community_links.open() as stream:
            for line in stream:
                row = json.loads(line)
                community.setdefault(row.pop("uuid"), []).append(row)
    github = {}
    if args.github_metadata:
        for path in sorted(args.github_metadata.glob("*.json"), key=lambda path: (path.stat().st_mtime_ns, path.name)):
            github.update(json.loads(path.read_text()))
    readmes = {}
    if args.github_readmes:
        for path in sorted(args.github_readmes.glob("*.json")):
            row = json.loads(path.read_text())
            if row["status"] == "observed":
                key = row["repository"].lower(), row["revision"]
                readmes[key] = {key: value for key, value in row.items() if key != "text"}
    release_readmes = {}
    if args.release_readmes:
        for path in sorted(args.release_readmes.glob("*.json")):
            row = json.loads(path.read_text())
            release_readmes.setdefault(row["uuid"], []).append({key: value for key, value in row.items() if key != "text"})
    readme_reviews = {uuid: rows[0] for uuid, rows in by_uuid(README_SOURCE_REVIEWS).items()}
    reviewed_bodies = {path.name: sha256(path.read_bytes()).hexdigest()
                       for path in args.reviewed_release_readmes.glob("*.json")} if args.reviewed_release_readmes else {}
    release_ci = release_observations(args.release_ci)
    runtime = runtime_observations(args.runtime_root, args.registry_generation) if args.runtime_root else {}
    release_fields = release_observations(args.release_fields)
    release_tags = read_release_tags(args.runtime_root) if args.runtime_root else {}
    if args.runtime_root:
        normalize_platforms(release_fields, args.runtime_root)
    archive_receipts = exact_archive_observations(args.release_receipts)
    downstream = downstream_references(args.downstream_references, args.registry, release_fields)
    assertion = json.loads(SELECTED_ASSERTION.read_text()) if SELECTED_ASSERTION.is_file() else None
    suites = {suite["request"]["uuid"]: suite
              for path in PUBLISHER_SUITES if path.is_file()
              for suite in [json.loads(path.read_text())]}
    downloads = json.loads(args.downloads.read_text()) if args.downloads else {}
    download_counts = downloads.pop("counts", {})
    trend = downloads.pop("trend", {})
    trend_counts = downloads.pop("trend_counts", {})
    daily_counts = downloads.pop("daily_counts", {})
    tests, pkgeval_origin = {}, {}
    pkgeval_history = load_snapshot_history(args.previous_catalog) if args.previous_catalog else {}
    if PKGEVAL_HISTORY_BOOTSTRAP.is_file():
        with PKGEVAL_HISTORY_BOOTSTRAP.open() as stream:
            for row in map(json.loads, stream):
                pkgeval_history[row["uuid"]] = [row, *pkgeval_history.get(row["uuid"], ())]
    if args.pkgeval:
        raw = read_pkgeval(args.pkgeval)
        report = read_report(raw)
        run = report["run"]
        tests = report["tests"]
        pkgeval_origin = {
            "source": report_url(run), "run": run,
            "report_sha256": sha256(raw).hexdigest(),
            "date": report["date"], "julia_build": report["build"], "platform": None,
            "logs": f"{RUN_ROOT}/{run}/logs/primary/",
        }
    latest = {}
    if args.build_queue:
        with args.build_queue.open() as stream:
            for line in stream:
                _, uuid, version = line.rstrip("\n").split("\t")
                latest[uuid] = version
    builds = {}
    if args.build_results:
        for path in sorted(args.build_results.glob("*.json")):
            row = json.loads(path.read_text())
            builds[row["uuid"], row["version"]] = row
    labels = {}
    release_purpose = by_uuid(RELEASE_PURPOSE_INPUT)
    for directory in (EDITORIAL_V, EDITORIAL_W, EDITORIAL_X, EDITORIAL_Y, EDITORIAL_Z, EDITORIAL_ZA):
        if (path := directory / "release-purpose.jsonl").is_file():
            for uuid, entries in by_uuid(path).items():
                release_purpose[uuid].extend(entries)
    for label_file in reversed(args.labels):
        with label_file.open() as stream:
            for line in stream:
                row = json.loads(line)
                labels[row["uuid"]] = {key: row[key] for key in ("labels", "review") if key in row}
    publication_links = defaultdict(set)
    publication_aliases = {}
    if args.publication_links and args.publication_links.is_file():
        for url, links in json.loads(args.publication_links.read_text()).items():
            publication_links[source_key(url)].update(
                link for link in links if link.startswith(("https://doi.org/", "https://zenodo.org/records/"))
                and not link.startswith("https://doi.org/10.21105/jcon."))
        for directory in args.directories:
            if directory.name not in {"sourcehut-projects", "bitbucket-projects"}:
                continue
            for path in directory.glob("*.json"):
                observation = json.loads(path.read_text())
                if observation["status"] == "verified":
                    links = publication_links.get(source_key(observation["repository"]), [])
                    publication_aliases.setdefault(observation["uuid"], set()).update(links)

    for directory in args.directories:
        for path in sorted(directory.glob("*.json")):
            record = json.loads(path.read_text())
            counts[record["status"]] += 1
            if record["status"] != "verified":
                continue
            uuid = record["uuid"]
            if uuid in authorities:
                authority = authorities[uuid]
                repository = record["repository"]
                subdir = record["subdir"]
                bundled_path = (authority["source_file"].rsplit("/", 1)[0]
                                if authority["provenance_type"] == "julia_release_bundled_stdlib" else None)
                if (source_key(repository), subdir) != (source_key(authority["repository"]), bundled_path):
                    forge = record.get("forge") or {}
                    revision = ((forge.get("defaultBranchRef") or {}).get("target") or {}).get("oid")
                    evidence = {key: record[key] for key in ("name", "repository", "subdir", "module_oid")
                                if key in record}
                    evidence.update(revision=revision, discovered_via=directory.name, status="verified_project")
                    copies[uuid][(source_key(repository), subdir or "", revision or "", directory.name)] = evidence
                continue
            discoveries[uuid].append((directory.name, record))
    for row in reviewed_projects:
        if row["status"] == "verified":
            discoveries[row["uuid"]].append(("reviewed_local_code", row))

    partial = args.output.with_suffix(".partial")
    with partial.open("w") as target, args.registry.open() as stream:
        for line in stream:
            record = apply_registry_authority(json.loads(line), excluded)
            uuid = record["uuid"]
            if history := record.get("historical_registrations"):
                historical[uuid] = history
            if not record["registrations"]:
                continue
            for registration in record["registrations"]:
                registry = registration["registry"]
                if (registry["uuid"], registry["sha256"]) == (academic_registry["uuid"], academic_registry["sha256"]):
                    install = academic_registry["install_registry"]
                    registry.update(url=install["url"], publisher_install=install)
            archive_observations = [row for row in archive_receipts.get(uuid, ())
                                    if matches_release(record, row, latest_only=False)]
            if archive_observations:
                record["release_observations"] = archive_observations
            add_recovered_registry_source(record, recovered_sources.get(uuid))
            restore_reviewed_origin(record, origin_reviews)
            normalized = source_key(record["repository"])
            redirects = [row for row in redirect_reviews[uuid] if row["name"] == record["name"] and any(
                (row["registry"], row["registry_archive_sha256"], source_key(row["declared_repository"]), row["subdir"]) ==
                (claim["registry"]["uuid"], claim["registry"]["sha256"], source_key(claim["repository"]), claim["subdir"])
                for claim in record["registrations"])]
            if redirects:
                record["registry_origin_redirects"] = redirects
            source_check = registry_source_checks.get(uuid)
            if (source_check and source_check["name"] == record["name"] and
                    (source_key(source_check["repo"]), source_check["subdir"] or "") == project_location(record) and
                    any(entry["registry"]["uuid"] == source_check["registry"] for entry in record["registrations"])):
                record["registry_source_observation"] = source_check
            different_publisher = (record.get("registry_source_observation") or {}).get("status") == "current_project_differs"
            name = normalized.removeprefix("https://github.com/")
            observed_forge = github.get(name) or {}
            canonical = observed_forge.get("nameWithOwner", name).lower()
            observed_forge = github.get(canonical) or observed_forge
            revision = (observed_forge.get("defaultBranchRef") or {}).get("target", {}).get("oid")
            observed_readme = readmes.get((canonical, revision)) if not record["subdir"] else None
            if not different_publisher and matching_metadata(name, observed_forge):
                record["forge"] = observed_forge
                if observed_readme:
                    record["readme"] = observed_readme
            if uuid not in authorities and discoveries[uuid] and not different_publisher:
                retain_discovered_publishers(record, discoveries[uuid], fixture_exclusions,
                                             unregistered_projects[uuid], reviews)
            if uuid in latest:
                record["latest_version"] = latest[uuid]
                if (uuid, latest[uuid]) in builds:
                    record["build"] = builds[uuid, latest[uuid]]
            builds_for_release = [dict(row, release_current=row["version"] == record.get("latest_version"))
                                  for row in runtime.get(uuid, [])
                                  if row["name"] == record["name"] and matches_release(record, row, latest_only=False)]
            if builds_for_release:
                record["runtime_observations"] = builds_for_release
                current = [row for row in builds_for_release if row["release_current"] and row["environment_current"]]
                if current:
                    record["current_runtime_status"] = ("loaded" if any(row["runtime_status"] == "verified" for row in current)
                                                        else "attempted")
            if (official_row := official_packages.get(uuid)) and official_row["name"] == record["name"]:
                general = next((entry for entry in record["registrations"] if entry["registry"]["uuid"] == GENERAL), None)
                if general:
                    matched = {version: value for version, value in official_row["releases"].items()
                               if general["versions"].get(version, {}).get("git-tree-sha1") == value["tree"]}
                    if matched:
                        record["official_advisories"] = {**official_row, "releases": matched,
                            **{key: official[key] for key in ("source", "source_revision", "feed_sha256", "observed_at",
                                                             "registry_generation")}}
            if advisories[uuid]:
                pilot, = advisories[uuid]
                matched = {version: row for version, row in pilot["releases"].items()
                           if matches_release(record, dict(row, version=version, registry=pilot["registry"]), latest_only=False)}
                if matched:
                    record["advisory_pilot"] = {**pilot, "releases": matched}
            add_release_identity_conflicts(record, reviewed_conflicts.get(uuid, ()), readme_reviews.get(uuid),
                                           release_fields.get(uuid, ()))
            for row in readme_locators.get(uuid, ()):
                if row["name"] != record["name"] or not attributable_release(record, row, latest_only=False):
                    continue
                origin = next(entry for entry in record["registrations"] if entry["registry"]["uuid"] == row["registry"])
                if reviewed_readme_locator(row, origin["repository"], origin.get("subdir")):
                    record.setdefault("reviewed_readme_locators", []).append(row)
            for row in source_reviews.get(uuid, ()):
                if row["name"] != record["name"] or not attributable_release(record, row, latest_only=False):
                    continue
                origin = next(entry for entry in record["registrations"] if entry["registry"]["uuid"] == row["registry"])
                if reviewed_source_scope(row, origin["repository"], origin.get("subdir")):
                    record.setdefault("release_source_reviews", []).append(row)
            if not different_publisher:
                add_publisher_alias(record, publisher_aliases.get(uuid, ()),
                                    observed_forge=observed_forge, observed_readme=observed_readme)
            readme_conflict = apply_readme_source_review(record, readme_reviews.get(uuid), reviewed_bodies,
                                                         observed_readme=observed_readme)
            if readme_conflict:
                counts["publisher_readme_conflict"] += 1
                counts["checked_conflict_release_readme"] += "readme" in record
            elif not record.get("readme"):
                fallback = next((row for row in release_readmes.get(uuid, []) if attributable_release(record, row)), None)
                if fallback:
                    record["readme"] = fallback
                    counts["release_readme"] += 1
            add_download_observation(record, downloads, download_counts, daily_counts, trend, trend_counts)
            add_pkgeval(record, tests, pkgeval_origin)
            if uuid in pkgeval_history:
                restore_historical_results(record, pkgeval_history[uuid])
            counts["pkgeval_latest"] += "pkgeval" in record
            links = set(publication_links.get(normalized, [])) | publication_aliases.get(uuid, set())
            if links and not record["subdir"] and not readme_conflict and not different_publisher:
                record["publications"] = sorted(links)
            add_labels(record, labels.get(uuid, {}))
            add_topics(record, reviewed_topics.get(uuid, []))
            add_topics(record, newly_reviewed_topics[uuid])
            purposes = [
                *release_purpose.get(uuid, ()),
                *(row for row in reviewed_release_purpose.get(uuid, ()) if row["name"] == record["name"]),
                *(row for row in release_topics.get(uuid, ()) if row["name"] == record["name"]),
            ]
            add_description(record, reviews, archive_observations,
                            args.release_receipts.parent if args.release_receipts else None, purposes)
            add_release_purpose(record, purposes)
            if uuid in legacy_binary:
                add_legacy_binary(record, legacy_binary[uuid])
            readme = record.get("readme") or {}
            add_documentation(record, documentation[uuid], manuals.get((uuid, readme.get("source"), readme.get("oid"))))
            if release_tag := accepted_release_tag(record, release_tags.get(uuid)):
                record["registered_release_tag"] = release_tag
                counts["registered_release_tags"] += 1
            fields = [row for row in release_fields.get(uuid, []) if matches_release(record, row, latest_only=False)]
            by_coordinate = {}
            for row in reviewed_fields.get(uuid, []):
                if row["name"] != record["name"] or not attributable_release(record, row, latest_only=False):
                    continue
                registration = next(entry for entry in record["registrations"] if entry["registry"]["uuid"] == row["registry"])
                if (source_key(registration["repository"]), registration.get("subdir")) == (source_key(row["repository"]), row["subdir"]):
                    proof = bare_fields(row)
                    coordinate = release_coordinate(proof)
                    if coordinate in by_coordinate:
                        merge_bare_files(by_coordinate[coordinate], proof)
                    else:
                        by_coordinate[coordinate] = proof
            bare = list(by_coordinate.values())
            if bare:
                counts["bare_release_fields"] += len(bare)
                record["bare_release_fields"] = bare
            existing = {release_coordinate(row): row for row in fields}
            for proof in bare:
                field = existing.get(release_coordinate(proof))
                if field:
                    merge_bare_files(field, proof)
                else:
                    fields.append(proof)
            for row in matched_projects.get(uuid, ()):
                if not attributable_release(record, row, latest_only=False):
                    continue
                registration = next(entry for entry in record["registrations"] if entry["registry"]["uuid"] == row["registry"])
                origin = registration["repository"] or (registration.get("verified_public_origin") or {}).get("repository")
                if source_key(origin) != source_key(row["source"]):
                    continue
                existing_field = next((field for field in fields if release_coordinate(field) == release_coordinate(row)), None)
                if existing_field is None:
                    fields.append(row)
                elif not existing_field.get("project") and not existing_field.get("project_identity"):
                    existing_field["project"] = {**row["project"], "verification": row["verification"]}
                elif (existing_field.get("verification") == "exact_bare_git_tree"
                      and (project := existing_field.get("project")) and not project.get("source")
                      and row["project"].get("source")
                      and all(project.get(key) == row["project"][key] for key in ("path", "blob"))):
                    project["source"] = row["project"]["source"]
                else:
                    continue
                counts["reviewed_matched_bare_project"] += 1
            if uuid in reviewed_licenses:
                counts["license_text_matches"] += match_license_files(bare, fields, reviewed_licenses[uuid])
            if fields:
                record["release_fields"] = fields
                app_names = sorted({app["executable"].lower() for field in fields if attributable_release(record, field)
                                    for app in field.get("pkg_apps", {}).get("executables", [])})
                if app_names:
                    record["pkg_app_names"] = app_names
                describe_binary_products(record, fields)
                citation_matches = [row for row in citations[uuid] if any(
                    (field["source"], field["tree"], field["version"]) ==
                    (row["source"], row["tree"], row["version"]) and
                    (not row.get("registry") or field["registry"] == row["registry"]) and
                    (not row.get("project_blob") or (field.get("project") or {}).get("blob") == row["project_blob"]) and
                    any(file["blob"] == row["blob"] and file["path"] == row["path"]
                        for file in field.get("citations", [])) for field in fields)
                    and (not row.get("archive_sha256") or any(
                        archive["status"] == "verified_exact_tree"
                        and release_coordinate(archive) == release_coordinate(row)
                        and archive["archive_sha256"] == row["archive_sha256"]
                        for archive in record.get("release_observations", ())))]
                if citation_matches:
                    record["citation_metadata"] = citation_matches
            checks = [row for row in release_ci.get(uuid, []) if matches_release(record, row, latest_only=False)]
            if checks:
                record["upstream_ci"] = checks
                counts["upstream_ci_observed"] += any(row["status"] == "observed" for row in checks)
            add_example(record, examples)
            add_community_links(record, community)
            history = [entry for entry in source_history[uuid] if entry["name"] == record["name"]
                       and project_location(entry) == project_location(record)
                       and entry["kind"] != "historical_publisher_lineage"
                       and (entry["kind"] != "publisher_alternate_origin" or matches_release(record, entry, latest_only=False))
                       and (entry["kind"] != "publisher_package_migration" or attributable_release(record, entry, latest_only=False))]
            if history:
                record["source_history"] = history
            if uuid in downstream:
                record["downstream_references"] = downstream[uuid]
            add_execution_evidence(record, downstream.get(uuid, ()), assertion, suites.get(uuid), fields)
            if uuid == cross_runtime["uuid"] and attributable_release(record, cross_runtime, latest_only=False):
                record["cross_runtime_test"] = cross_runtime
            add_archived_origins(record, archived_origins.get(uuid, ()))
            if (observation := historical_observations.get(uuid)) and observation["name"] == record["name"]:
                record["historical_registry_observation"] = observation
            counts["reviewed_description"] += "description_evidence" in record
            if uuid in authorities:
                shipped[uuid] = record
            else:
                target.write(json.dumps(publication_record(record, args.runtime_root), ensure_ascii=False) + "\n")
            known.add(uuid)
            counts["registered"] += 1
        for uuid, claims in sorted(discoveries.items()):
            if uuid in known or uuid in authorities:
                continue
            record, location_count, origins, filtered = resolve_discovery(claims, fixture_exclusions)
            counts["filtered_fixture_locations"] += len(filtered)
            if not record:
                reason = "environment_only_uuids" if all(row.get("disposition") == "repository_benchmark_environment"
                                                         for row in filtered) else "fixture_only_uuids"
                counts[reason] += 1
                tombstones[uuid] = filtered
                continue
            if uuid in historical:
                # Only a single, independently confirmed project can replace a fixture-only authority.
                if location_count != 1:
                    continue
                record = {**record, "historical_registrations": historical[uuid]}
            relationships = matching_relationships(origins, source_relationships[uuid])
            selected, authority = reviewed_descendant(claims, origins, relationships) if location_count > 1 else (None, None)
            if selected:
                record = {**record, **selected}
                counts["reviewed_source_authority"] += 1
            if location_count > 1 and not selected:
                counts["unresolved_origins"] += 1
                record = {"uuid": uuid, "name": record["name"], "registrations": [], "repository": None,
                          "subdir": None, "source_authority": {"status": "unresolved", "claims": origins,
                                                             "excluded_locations": filtered}}
                if consensus := matching_claim_readmes(claims, origins):
                    record["source_authority"]["shared_readme"] = consensus
                    add_shared_purpose(record, consensus, shared_reviews.get(uuid))
                    counts["reviewed_description"] += "description_evidence" in record
                add_unresolved_label_review(record, labels.get(uuid, {}))
                if relationships:
                    record["source_authority"]["relationships"] = relationships
            else:
                counts["single_discovery_origin"] += not selected
                record = publisher_project(record, unregistered_projects[uuid])
                if not authority and not filtered:
                    add_publisher_archive_proof(record, archived_origins.get(uuid, ()))
                lineage = [entry for entry in source_history[uuid] if entry["kind"] == "historical_publisher_lineage"
                           and entry["name"] == record["name"] and project_location(entry) == project_location(record)
                           and (entry["current"]["commit"], entry["current"]["project_blob"], entry["current"]["module_blob"])
                           == (project_revision(record), record.get("project_blob"), record.get("module_oid"))]
                if lineage and location_count == 1:
                    record["source_history"] = lineage
                if not record.get("readme"):
                    for row in publisher_readmes.get(uuid, ()):
                        if readme := reviewed_publisher_readme(record, row):
                            record["readme"] = readme
                            break
                related = [(row["repository"], row) for row in related_discoveries.get(uuid, ())
                           if row["name"] == record["name"] and row["observed_with"] == record["repository"]
                           and row["repository"] != record["repository"]]
                if related:
                    retain_discovered_publishers(record, related, {}, unregistered_projects[uuid], reviews)
                    for observation in record.get("publisher_observations", []):
                        proof = next(row["relationship_evidence"] for origin, row in related if origin == observation["repository"])
                        observation["relationship_evidence"] = proof
                links = publication_links.get(source_key(record["repository"]), [])
                if links and not record["subdir"]:
                    record["publications"] = sorted(set(links))
                add_labels(record, labels.get(uuid, {}))
                add_description(record, reviews)
                description = record.get("description_evidence") or {}
                if description.get("method") in {"reviewed_package_module_description", "reviewed_publisher_readme_description"} and description.get("labels"):
                    add_topics(record, [dict(description, module=description["method"] == "reviewed_package_module_description", labels=[
                        dict(label, confidence="high", method=description["method"], source=description["source"],
                             revision=description["blob"]) for label in description["labels"]])])
                add_topics(record, reviewed_topics.get(uuid, []))
                add_topics(record, newly_reviewed_topics[uuid])
                readme = record.get("readme") or {}
                add_documentation(record, documentation[uuid], manuals.get((uuid, readme.get("source"), readme.get("oid"))))
                add_community_links(record, community)
                add_download_observation(record, downloads, download_counts, daily_counts)
                counts["reviewed_description"] += "description_evidence" in record
                if authority:
                    record["source_authority"] = {"status": authority["selection"], "claims": origins,
                                                  "relationships": [authority], "excluded_locations": filtered}
                elif filtered:
                    record["source_authority"] = {"status": "single_remaining_location", "claims": origins,
                                                  "excluded_locations": filtered}
            add_archived_origins(record, archived_origins.get(uuid, ()))
            for proof in source_tests.get(uuid, ()):
                add_publisher_source_tests(record, dict(proof, uuid=uuid))
            counts["unregistered"] += 1
            known.add(uuid)
            target.write(json.dumps(publication_record(record, args.runtime_root), ensure_ascii=False) + "\n")
        for uuid, authority in authorities.items():
            record = shipped.get(uuid, {"uuid": uuid, "registrations": []})
            evidence = [row for _, row in sorted(copies[uuid].items())]
            project = next((row for row in stdlib_projects[uuid]
                            if row["sha256"] == authority["project_sha256"] and row["revision"] == authority["repo_revision"]
                            and row["julia_version"] == authority["julia_version"]), None)
            if project:
                source = authority["source"].replace("/tree/", "/blob/", 1) + "/Project.toml"
                record["project_declarations"] = {**project, "source": source}
            counts["standard_library"] += 1
            counts["stdlib_without_registration"] += not record["registrations"]
            apply_stdlib(record, authority, evidence)
            add_community_links(record, community)
            if uuid in downstream:
                record["downstream_references"] = downstream[uuid]
            for entry in shipped_topics[uuid]:
                record["labels"] = [label for label in entry["labels"]
                                    if (label["revision"], label["julia_version"]) ==
                                    (authority["repo_revision"], authority["julia_version"])]
            add_shipped_review(record, authority, shipped_reviews[uuid], example_receipt, example_lines)
            add_tar_roundtrip(record, authority, tar_receipt, tar_recipe)
            target.write(json.dumps(publication_record(record, args.runtime_root), ensure_ascii=False) + "\n")
    for uuid, history in historical.items():
        if uuid not in known and uuid not in authorities:
            tombstones.setdefault(uuid, []).extend(history)
            counts["fixture_registry_only_uuids"] += 1
    partial.replace(args.output)
    if args.fixture_tombstones:
        args.fixture_tombstones.write_text(json.dumps(tombstones, sort_keys=True) + "\n")
    print(json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    main()
