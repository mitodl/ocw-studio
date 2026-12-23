import React, { useCallback, useEffect, useRef, useState } from "react"

import { debouncedFetch, getCookie } from "../lib/api/util"
import { siteApiContentUrl } from "../lib/urls"
import { SharedContentResult, WebsiteContent } from "../types/websites"

interface Props {
  websiteName: string
  contentType: string
  labelSingular: string
  onCopied: (content: WebsiteContent) => void
  /** Told whether an existing item is chosen, so the form can be turned off */
  onSelectionChange: (selected: boolean) => void
}

/**
 * Shown above the "add" form of a collection that is shared between sites.
 * Searches the same collection on other sites and lists the matches as a
 * choice. Choosing one turns the form off and offers to copy that item into
 * this site, so the author doesn't type a second version of something that
 * exists.
 */
export default function SharedContentSearch(props: Props): JSX.Element {
  const { websiteName, contentType, labelSingular, onCopied } = props
  const { onSelectionChange } = props
  const [query, setQuery] = useState("")
  const [results, setResults] = useState<SharedContentResult[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [selected, setSelected] = useState<SharedContentResult | null>(null)
  const [copying, setCopying] = useState(false)
  const latestSearch = useRef(0)

  const baseUrl = siteApiContentUrl.param({ name: websiteName }).toString()
  const label = labelSingular.toLowerCase()

  useEffect(() => {
    onSelectionChange(selected !== null)
  }, [selected, onSelectionChange])
  useEffect(() => () => onSelectionChange(false), [onSelectionChange])

  const search = useCallback(
    async (text: string) => {
      const searchNumber = ++latestSearch.current
      setQuery(text)
      setError(null)
      setSelected(null)
      if (text.trim().length < 2) {
        setResults(null)
        return
      }
      const url = `${baseUrl}shared/?type=${encodeURIComponent(
        contentType,
      )}&q=${encodeURIComponent(text)}`
      let response
      try {
        response = await debouncedFetch("shared-content", 300, url, {
          credentials: "include",
        })
      } catch {
        response = { ok: false } as Response
      }
      if (!response || searchNumber !== latestSearch.current) {
        return // superseded by a later keystroke
      }
      if (!response.ok) {
        setError("Search failed.")
        return
      }
      const json = await response.json()
      if (searchNumber === latestSearch.current) {
        setResults(json.results)
      }
    },
    [baseUrl, contentType],
  )

  const copy = useCallback(async () => {
    if (!selected) {
      return
    }
    setCopying(true)
    setError(null)
    try {
      const response = await fetch(`${baseUrl}copy_shared/`, {
        method: "POST",
        credentials: "include",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFTOKEN": getCookie("csrftoken"),
        },
        body: JSON.stringify({ type: contentType, text_id: selected.text_id }),
      })
      if (!response.ok) {
        setError(`Could not add this ${label}.`)
        return
      }
      onCopied(await response.json())
    } catch {
      setError(`Could not add this ${label}.`)
    } finally {
      setCopying(false)
    }
  }, [baseUrl, contentType, label, onCopied, selected])

  return (
    <div className="shared-content-search mb-4 pb-3 border-bottom">
      <label htmlFor="shared-content-search-input" className="font-weight-bold">
        Search existing {label}s
      </label>
      <input
        id="shared-content-search-input"
        type="text"
        className="form-control"
        placeholder="Start typing a name"
        value={query}
        autoComplete="off"
        onChange={(event) => search(event.target.value)}
      />
      {error ? <div className="form-error mt-1">{error}</div> : null}
      {results !== null && results.length === 0 ? (
        <div className="text-muted mt-2">
          No match on other sites. Fill in the form below to add a new one.
        </div>
      ) : null}
      {results && results.length > 0 ? (
        <div role="radiogroup" aria-label={`Existing ${label}s`}>
          {results.map((result) => (
            <div className="form-check mt-2" key={result.text_id}>
              <input
                type="radio"
                className="form-check-input"
                name="shared-content-choice"
                id={`shared-content-${result.text_id}`}
                checked={selected?.text_id === result.text_id}
                disabled={copying}
                onChange={() => setSelected(result)}
              />
              <label
                className="form-check-label"
                htmlFor={`shared-content-${result.text_id}`}
              >
                <span className="font-weight-bold">{result.title}</span>
                <span className="text-muted ml-2">
                  on {result.site_count}{" "}
                  {result.site_count === 1 ? "site" : "sites"}:{" "}
                  {result.sites.map((site) => site.short_id).join(", ")}
                  {result.site_count > result.sites.length ? ", ..." : ""}
                </span>
              </label>
            </div>
          ))}
          <div className="form-check mt-2">
            <input
              type="radio"
              className="form-check-input"
              name="shared-content-choice"
              id="shared-content-new"
              checked={selected === null}
              disabled={copying}
              onChange={() => setSelected(null)}
            />
            <label className="form-check-label" htmlFor="shared-content-new">
              None of these. Add a new {label} with the form below.
            </label>
          </div>
        </div>
      ) : null}
      {selected ? (
        <div className="mt-3">
          <div className="text-muted mb-2">
            {selected.title} will be copied into this site, so the form below is
            turned off.
          </div>
          <button
            type="button"
            className="btn cyan-button px-3 py-1"
            disabled={copying}
            onClick={copy}
          >
            {copying ? "Adding..." : `Add ${selected.title}`}
          </button>
          <button
            type="button"
            className="btn btn-link ml-2"
            disabled={copying}
            onClick={() => setSelected(null)}
          >
            Clear selection
          </button>
        </div>
      ) : null}
    </div>
  )
}
