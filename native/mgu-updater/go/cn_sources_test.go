package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestCNSourceIdentityAndChannels(t *testing.T) {
	list := []O{{"id": "mgu-store", "type": "github", "repo": "robertnisipeanu/mgu-store", "builtin": true},
		{"id": "installed-apps", "type": "https", "url": "https://mgu.walle.pw/mgu/idrive-apps/catalog.json"},
		{"id": "private", "type": "github", "repo": "owner/private"},
		{"id": "custom", "type": "https", "url": "https://example.org/catalog.json"}}
	origins := O{"an-app": O{"source": "installed-apps"}}
	got, err := cnNormalize(list, origins, O{}, "beta")
	if err != nil || len(got) != 3 {
		t.Fatalf("normalize: %v %v", got, err)
	}
	if got[0]["id"] != "mgu-store" || got[0]["url"] != cnRoot+"beta/mgu-store/catalog.json" || got[2]["id"] != "installed-apps" {
		t.Fatalf("identities/channel: %v", got)
	}
	if list[0]["type"] != "github" || origins["an-app"].(O)["source"] != "installed-apps" {
		t.Fatal("normalization changed persistent input")
	}
	collision := append(append([]O{}, list...), O{"id": "idrive-apps", "type": "file", "path": "/custom"})
	if _, err := cnNormalize(collision, origins, O{}, "stable"); err == nil {
		t.Fatal("custom source identity overwritten")
	}
	if _, err := cnNormalize(list, O{"a": O{"source": "installed-apps"}, "b": O{"source": "idrive-apps"}}, O{}, "stable"); err == nil {
		t.Fatal("ambiguous installed identities accepted")
	}
	if _, err := cnNormalize(list, origins, O{}, "unknown"); err == nil {
		t.Fatal("unknown channel accepted")
	}
}

func TestCNHTTPSReleaseCatalog(t *testing.T) {
	for _, channel := range []string{"stable", "beta"} {
		for i := range cnGroups {
			def := cnDefinition(&cnGroups[i], "", channel)
			doc := goodCatalog()
			doc["distribution"] = cnDistribution
			doc["release_channel"] = channel
			net := &fetcher{stub: func(req) (*got, error) {
				return &got{data: []byte(toJSON(doc)), headers: O{}, inMemory: true}, nil
			}}
			reader := httpsReader{s: def, ctx: &sourceCtx{net: net}}
			cat, err := reader.catalog(nil)
			if err != nil || cat.ReleaseChannel != channel || len(cat.Components) != 2 {
				t.Fatalf("%v: %v %v", def, cat, err)
			}
			doc["release_channel"] = map[string]string{"stable": "beta", "beta": "stable"}[channel]
			if _, err := reader.catalog(nil); err == nil {
				t.Fatal("accepted another channel")
			}
			doc["release_channel"] = channel
			doc["components"] = []any{}
			if _, err := reader.catalog(nil); err == nil {
				t.Fatal("accepted an empty catalog")
			}
			doc = O{"packages": []any{}}
			if _, err := reader.catalog(nil); err == nil {
				t.Fatal("accepted a package index")
			}
		}
	}
}

func TestCNCatalogBoundaryAndCache(t *testing.T) {
	def := cnDefinition(&cnGroups[0], "", "beta")
	doc := O{"mode": "catalog", "distribution": cnDistribution, "releaseChannel": "beta", "components": []any{O{"artifact": O{"url": "packages/abc/a.tgz"}, "icon": "icons/abc/a.png"}}}
	if err := cnValidateCatalog(def, doc); err != nil {
		t.Fatal(err)
	}
	entry := obj(arr(doc["components"])[0])
	a := obj(entry["artifact"])
	for _, raw := range []string{"https://github.com/a/b", "../outside.tgz", "https://mgu.walle.pw/mgu/cn/mgu-store/a.tgz", "https://user@mgu.walle.pw/mgu/cn/beta/mgu-store/a.tgz", "packages/a.tgz?token=x"} {
		a["url"] = raw
		if err := cnValidateCatalog(def, doc); err == nil {
			t.Errorf("accepted %s", raw)
		}
	}
	a["url"] = "packages/abc/a.tgz"
	doc["releaseChannel"] = "stable"
	if cnValidateCatalog(def, doc) == nil {
		t.Fatal("wrong channel accepted")
	}
	if cnCacheKey(def) == cnCacheKey(cnDefinition(&cnGroups[0], "", "stable")) {
		t.Fatal("cache aliases channels")
	}
	// This is the key persisted by the released JavaScript updater.
	if key := cnCacheKey(cnDefinition(&cnGroups[0], "", "stable")); key != "aed243a8350a330f1a774b75ed5a175744bea06d0a0819e1a497ba4bfad288e5" {
		t.Fatalf("legacy key %s", key)
	}
}

func TestCNRuntimePreservesCredentialsAndBlocksGithub(t *testing.T) {
	dir := t.TempDir()
	creds := filepath.Join(dir, "credentials")
	if err := os.MkdirAll(creds, 0700); err != nil {
		t.Fatal(err)
	}
	secret := filepath.Join(creds, "mgu-store.json")
	before := []byte(`{"token":"owner-token"}`)
	if err := os.WriteFile(secret, before, 0600); err != nil {
		t.Fatal(err)
	}
	sources := filepath.Join(dir, "sources.json")
	original := []byte(`{"schema":1,"sources":[{"id":"mgu-store","type":"github","repo":"robertnisipeanu/mgu-store","builtin":true},{"id":"kept","type":"github","repo":"owner/private"}]}`)
	if err := os.WriteFile(sources, original, 0600); err != nil {
		t.Fatal(err)
	}
	u := testUpdater(t, map[string]string{"distribution_channel": cnDistribution, "release_channel": "beta", "credentials_dir": creds, "sources": sources, "stats_url": "https://stats.example/ping", "github_client_id": "client", "default_sources": "owner/new"})
	if len(u.stored) != 2 || u.stored[0]["type"] != "https" || len(u.tokens.all()) != 0 || u.conf["stats_url"] != "" {
		t.Fatalf("CN startup: %v", u.stored)
	}
	if u.scanTokens() {
		t.Fatal("CN scans credentials")
	}
	for _, op := range []string{"token-add", "token-remove", "login-start", "login-cancel", "source-probe", "stats"} {
		if u.handle(O{"op": op, "secret": u.secret}, nil, nil) == nil {
			t.Errorf("accepted %s", op)
		}
	}
	if u.sourceAdd(O{"type": "https", "url": "https://raw.githubusercontent.com/owner/repo/catalog.json"}, "") == nil {
		t.Fatal("GitHub URL accepted")
	}
	if err := u.saveSources(u.stored); err != nil {
		t.Fatal(err)
	}
	saved, _ := os.ReadFile(sources)
	if !strings.Contains(string(saved), "owner/private") {
		t.Fatal("excluded source lost on save")
	}
	now, _ := os.ReadFile(secret)
	if string(now) != string(before) {
		t.Fatal("credentials modified")
	}
	rt := u.src[selfSourceID]
	rt.status = "ok"
	rt.answered = true
	rt.distribution = cnDistribution
	rt.releaseChannel = "beta"
	for _, id := range []string{"mgu-updater", "mgu-deploy", "robertn_store"} {
		rt.components = append(rt.components, O{"id": id, "version": u.version, "artifact": O{"sha256": strings.Repeat("a", 64)}})
	}
	if !u.cnTrialReady() {
		t.Fatal("own healthy catalog cannot commit")
	}
	rt.releaseChannel = "stable"
	if u.cnTrialReady() {
		t.Fatal("trial accepts wrong channel")
	}
}

func TestCNMetadataSurvivesPlan(t *testing.T) {
	doc := `{"schema":2,"components":[{"id":"app","kind":"app","version":"1.2.0","artifact":{"name":"app@1.2.0.tgz","size":12,"sha256":"` + strings.Repeat("a", 64) + `"},"releaseNotes":[{"version":"1.2.0","upstreamVersion":"1.1.0","cnRevision":1,"changes":["中文更新"]}],"contributors":[{"role":"author","name":"Benn","contribution":"导航卡片","source":"https://example.org/app"}]}]}`
	parsed, err := parseCatalog([]byte(doc))
	if err != nil {
		t.Fatal(err)
	}
	rows := plan([]resolvedRow{{entry: parsed.components[0], source: "cn"}}, nil)
	if len(arr(rows[0]["releaseNotes"])) != 1 || len(arr(rows[0]["contributors"])) != 1 {
		t.Fatalf("metadata lost: %v", rows)
	}
	if len(releaseNotesOf([]any{O{"version": "9.0.0", "changes": []any{"future"}}}, "1.2.0")) != 0 {
		t.Fatal("future note accepted")
	}
}

func TestCNCacheFailureReleasesCheck(t *testing.T) {
	u := testUpdater(t, map[string]string{"distribution_channel": cnDistribution})
	def := O{"id": "local", "type": "file", "path": "/unused"}
	cat := &listing{Mode: "catalog", Components: []O{}}
	rt := &runtime{def: def, reader: &slowIconReader{listing: cat}}
	u.src["local"] = rt
	blocked := filepath.Dir(u.cacheFile("local"))
	if err := os.MkdirAll(filepath.Dir(blocked), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(blocked, []byte("blocked"), 0600); err != nil {
		t.Fatal(err)
	}
	check := func() {
		u.mu.Lock()
		f := u.checkSource("local", &readWith{cat: cat, codes: u.codesKey(def)})
		u.mu.Unlock()
		<-f.done
		u.mu.Lock()
		defer u.mu.Unlock()
		if rt.checking != nil {
			t.Fatal("source check remains busy")
		}
	}
	check()
	if rt.status != "error" || !rt.failed {
		t.Fatalf("failed cache write accepted: %s %v", rt.status, rt.err)
	}
	if err := os.Remove(blocked); err != nil {
		t.Fatal(err)
	}
	check()
	if rt.status != "ok" {
		t.Fatalf("source did not recover: %s %v", rt.status, rt.err)
	}
}

func TestCNPreReadCatalogBoundary(t *testing.T) {
	u := testUpdater(t, map[string]string{"distribution_channel": cnDistribution, "release_channel": "stable"})
	def := cnDefinition(&cnGroups[0], "", "stable")
	// A pre-read catalog follows the same boundary checks as a fresh response.
	rt := &runtime{def: def, reader: &slowIconReader{}}
	u.src[selfSourceID] = rt
	u.mu.Lock()
	f := u.checkSource(selfSourceID, &readWith{cat: &listing{Mode: "catalog"}, codes: u.codesKey(def)})
	u.mu.Unlock()
	<-f.done
	u.mu.Lock()
	defer u.mu.Unlock()
	if rt.status != "error" || rt.checking != nil {
		t.Fatalf("foreign pre-read catalog accepted: %s", rt.status)
	}
}
