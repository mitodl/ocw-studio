import React, { useCallback, useState } from "react"

import { debouncedFetch, getCookie } from "../lib/api/util"
import { siteApiContentUrl } from "../lib/urls"
import { SharedContentResult, WebsiteContent } from "../types/websites"

interface Props {
  websiteName: string
  contentType: string
  labelSingular: string
  onCopied: (content: WebsiteContent) => void
}

/**
 * Shown above the "add" form of a collection that is shared between sites.
 * Searches the same collection on other sites, and copies a match into this
 * site so the author doesn't type a second version of something that exists.
 */
export default function SharedContentSearch(props: Props): JSX.Element {
  const { websiteName, contentType, labelSingular, onCopied } = props
  const [query, setQuery] = useState("")
  const [results, setResults] = useState<SharedContentResult[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [copying, setCopying] = useState<string | null>(null)

  const baseUrl = siteApiContentUrl.param({ name: websiteName }).toString()

  const search = useCallback(
    async (text: string) => {
      setQuery(text)
      setError(null)
      if (text.trim().length < 2) {
        setResults(null)
        return
      }
      const url = `${baseUrl}shared/?type=${encodeURIComponent(
        contentType,
      )}&q=${encodeURIComponent(text)}`
      const response = await debouncedFetch("shared-content", 300, url, {
        credentials: "include",
      })
      if (!response) {
        return // superseded by a later keystroke
      }
      if (!response.ok) {
        setError("Search failed.")
        return
      }
      const json = await response.json()
      setResults(json.results)
    },
    [baseUrl, contentType],
  )

  const copy = useCallback(
    async (textId: string) => {
      setCopying(textId)
      setError(null)
      const response = await fetch(`${baseUrl}copy_shared/`, {
        method: "POST",
        credentials: "include",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFTOKEN": getCookie("csrftoken"),
        },
        body: JSON.stringify({ type: contentType, text_id: textId }),
      })
      setCopying(null)
      if (!response.ok) {
        setError(`Could not add this ${labelSingular.toLowerCase()}.`)
        return
      }
      onCopied(await response.json())
    },
    [baseUrl, contentType, labelSingular, onCopied],
  )

  return (
    <div className="shared-content-search mb-4 pb-3 border-bottom">
      <label htmlFor="shared-content-search-input" className="font-weight-bold">
        Search existing {labelSingular.toLowerCase()}s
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
        <ul className="list-unstyled mt-2 mb-0 shared-content-results">
          {results.map((result) => (
            <li
              key={result.text_id}
              className="d-flex align-items-center justify-content-between py-1"
            >
              <span>
                <span className="font-weight-bold">{result.title}</span>
                <span className="text-muted ml-2">
                  on {result.site_count}{" "}
                  {result.site_count === 1 ? "site" : "sites"}:{" "}
                  {result.sites.map((site) => site.short_id).join(", ")}
                  {result.site_count > result.sites.length ? ", ..." : ""}
                </span>
              </span>
              <button
                type="button"
                className="btn cyan-button px-3 py-1 ml-2 text-nowrap flex-shrink-0"
                disabled={copying !== null}
                onClick={() => copy(result.text_id)}
              >
                {copying === result.text_id ? "Adding..." : "Use this"}
              </button>
            </li>
          ))}
        </ul>
      ) : null}
      {results && results.length > 0 ? (
        <div className="text-muted mt-2">
          Not one of these? Fill in the form below to add a new one.
        </div>
      ) : null}
    </div>
  )
}
