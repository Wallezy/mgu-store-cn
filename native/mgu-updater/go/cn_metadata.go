package main

import (
	"math"
	"regexp"
	"sort"
	"strings"
)

var cnControl = regexp.MustCompile(`[\x00-\x1f\x7f]`)
var cnCreditURL = regexp.MustCompile(`^https://[A-Za-z0-9.-]+(?::[0-9]+)?(?:/[^\s]*)?$`)

func cnPlain(v any, max int) bool {
	s, ok := v.(string)
	return ok && strings.TrimSpace(s) != "" && jsLen(s) <= max && !cnControl.MatchString(s)
}
func contributorsOf(value any) []any {
	result := []any{}
	list := arr(value)
	if len(list) > 12 {
		list = list[:12]
	}
	for _, v := range list {
		c := obj(v)
		if contains([]string{"author", "translation", "adaptation", "runtime", "assets"}, str(c, "role")) && cnPlain(c["name"], 160) && cnPlain(c["contribution"], 240) && cnPlain(c["source"], 240) && cnCreditURL.MatchString(str(c, "source")) {
			result = append(result, O{"role": c["role"], "name": strings.TrimSpace(str(c, "name")), "contribution": strings.TrimSpace(str(c, "contribution")), "source": c["source"]})
		}
	}
	return result
}
func releaseNotesOf(value any, version string) []any {
	result := []any{}
	seen := map[string]bool{}
	list := arr(value)
	if len(list) > 16 {
		list = list[:16]
	}
	for _, v := range list {
		n := obj(v)
		changes, ok := n["changes"].([]any)
		if !isSemver(n["version"]) || compareVersions(str(n, "version"), version) > 0 || seen[str(n, "version")] || !ok || len(changes) == 0 || len(changes) > 3 {
			continue
		}
		valid := true
		trimmed := []any{}
		for _, line := range changes {
			if !cnPlain(line, 32) {
				valid = false
				break
			}
			trimmed = append(trimmed, strings.TrimSpace(line.(string)))
		}
		if uv, has := n["upstreamVersion"]; has && !isSemver(uv) {
			valid = false
		}
		if revision, has := n["cnRevision"]; has {
			r, ok := revision.(float64)
			if !ok || r < 1 || r > 9007199254740991 || math.Trunc(r) != r {
				valid = false
			}
		}
		if !valid {
			continue
		}
		seen[str(n, "version")] = true
		note := O{"version": n["version"], "changes": trimmed}
		for _, k := range []string{"upstreamVersion", "cnRevision"} {
			if v, ok := n[k]; ok {
				note[k] = v
			}
		}
		result = append(result, note)
	}
	sort.SliceStable(result, func(i, j int) bool {
		return compareVersions(str(obj(result[i]), "version"), str(obj(result[j]), "version")) > 0
	})
	return result
}
