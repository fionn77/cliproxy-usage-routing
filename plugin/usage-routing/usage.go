package main

import (
	"net/http"
	"strings"
	"time"
)

// usage.json: the page's numbers for other programs, such as a desktop panel.
// Like the page it needs no key, so it holds only what the page shows: account
// short names, percentages, resets and limits. Fields are only ever added;
// anything else raises usageSchema.
const (
	usageSchema = 1
	usagePath   = "/usage.json"
)

type usageReport struct {
	Schema    int             `json:"schema"`
	Checked   string          `json:"checked"`    // when usage was last read, "" for never
	Stale     bool            `json:"stale"`      // the controller seems to have stopped
	Problem   string          `json:"problem"`    // why there is no usage, "" when there is
	LimitsURL string          `json:"limits_url"` // POST URL/limit sets a limit, "" when read-only
	Providers []usageProvider `json:"providers"`
}

type usageProvider struct {
	ID       string         `json:"id"`
	Accounts []usageAccount `json:"accounts"`
}

type usageAccount struct {
	Name    string        `json:"name"`
	On      bool          `json:"on"`     // in rotation, also while paused
	Paused  bool          `json:"paused"` // held back by a limit or Use only
	Next    bool          `json:"next"`   // new conversations start here
	Why     string        `json:"why"`
	Windows []usageWindow `json:"windows"`
}

type usageWindow struct {
	ID         string   `json:"id"` // five_hour or weekly
	Left       *float64 `json:"left"`
	ResetsAt   string   `json:"resets_at"`
	Limit      *int     `json:"limit"`     // % left at which the account pauses, null when off
	KeepPace   bool     `json:"keep_pace"` // paused while over pace by more than pace_points
	PacePoints int      `json:"pace_points"`
}

func usageOf(v view) usageReport {
	out := usageReport{Schema: usageSchema, Stale: v.Stale, Problem: v.Problem, Providers: []usageProvider{}}
	if v.Status == nil {
		return out
	}
	out.Checked = v.Status.UsageCheckedAt
	out.LimitsURL = v.Status.LimitsURL
	for _, p := range v.Status.Providers {
		provider := usageProvider{ID: p.Name, Accounts: []usageAccount{}}
		for _, a := range p.Accounts {
			why := append([]string{}, a.Reasons...)
			if a.Note != "" {
				why = append(why, a.Note)
			}
			provider.Accounts = append(provider.Accounts, usageAccount{
				Name: a.Account, On: a.Enabled || a.Stopped, Paused: a.Stopped, Next: a.Preferred,
				Why: strings.Join(why, "; "),
				Windows: []usageWindow{
					usageWindowOf("five_hour", a.FivePct, a.FiveISO, a.FiveLimit),
					usageWindowOf("weekly", a.WeekPct, a.WeekISO, a.WeekLimit),
				}})
		}
		out.Providers = append(out.Providers, provider)
	}
	return out
}

func usageWindowOf(id string, left *float64, resets string, limit limitControl) usageWindow {
	w := usageWindow{ID: id, Left: left, ResetsAt: resets, PacePoints: limit.PacePct,
		// A running "spend freely until" suspends the pace, as on the page.
		KeepPace: limit.Pace && limit.Until == ""}
	if limit.On {
		value := limit.Value
		w.Limit = &value
	}
	return w
}

func usageJSON(path string, now time.Time) []byte {
	return hubJSON(http.StatusOK, usageOf(loadStatus(path, now)))
}
