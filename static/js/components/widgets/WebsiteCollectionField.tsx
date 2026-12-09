import React, { useCallback, useEffect, useMemo, useRef, useState } from "react"

import SortableSelect, { SortableItem } from "./SortableSelect"
import { Option } from "./SelectField"
import {
  fetchWebsiteOptionsByUrlPath,
  useWebsiteSelectOptions,
  WebsiteOption,
} from "../../hooks/websites"

interface Props {
  name: string
  onChange: (event: any) => void
  value: SortableItem[]
}

interface WebsiteInfo {
  title: string
  courseNumber?: string | null
  term?: string | null
  year?: string | null
}

/**
 * Build the details string (e.g. "16.63J · Spring 2016") used to tell apart
 * courses that share a title: the course number, then the term and year. Parts
 * that are unavailable are left out, so it is empty when all of them are.
 */
export function courseDetailsText(
  courseNumber?: string | null,
  term?: string | null,
  year?: string | null,
): string {
  return [courseNumber, termYearText(term, year)].filter(Boolean).join(" · ")
}

/**
 * An option's full text (e.g. "System Safety, 16.63J, Spring 2016"), which
 * screen readers announce as the option is focused or selected. The commas
 * make them pause between the parts.
 */
export function courseOptionText(option: Option): string {
  const { label, courseNumber, term, year } = option as WebsiteOption
  return [label, courseNumber, termYearText(term, year)]
    .filter(Boolean)
    .join(", ")
}

function termYearText(term?: string | null, year?: string | null): string {
  return [term, year].filter(Boolean).join(" ")
}

/**
 * Render a course option in the dropdown menu: the title, with its course
 * number, term and year underneath in a smaller, muted font (no brackets).
 *
 * react-select uses this for both the menu and the selected value, so we key
 * off `context` and render the plain title once an option is selected.
 */
export function renderCourseOptionLabel(
  option: Option,
  meta: { context: "menu" | "value" },
): React.ReactNode {
  const { label, courseNumber, term, year } = option as WebsiteOption
  const subtitle = courseDetailsText(courseNumber, term, year)
  if (meta.context !== "menu" || !subtitle) {
    return label
  }
  return (
    <div>
      <div>{label}</div>
      <div className="course-option-subtitle">{subtitle}</div>
    </div>
  )
}

export default function WebsiteCollectionField(props: Props): JSX.Element {
  const { name, onChange, value } = props

  const [websiteMap, setWebsiteMap] = useState<Map<string, WebsiteInfo>>(
    new Map(value.map((item) => [item.id, { title: item.title }])),
  )

  /**
   * A little shim where we make a fake event 🤫
   *
   * Only the id and title are saved; the course details are display-only.
   */
  const onChangeShim = useCallback(
    (value: string[]) => {
      const updatedEvent = {
        target: {
          name: name.replace(/\.content$/, ""),
          value: value.map((id) => ({
            id,
            title: websiteMap.get(id)?.title ?? id,
          })),
        },
      }
      onChange(updatedEvent)
    },
    [onChange, websiteMap, name],
  )

  const { options, loadOptions } = useWebsiteSelectOptions("url_path", true)

  const rememberWebsites = useCallback((loaded: WebsiteOption[]) => {
    setWebsiteMap((cur) => {
      const newMap = new Map(cur)
      loaded.forEach(({ value, label, courseNumber, term, year }) => {
        newMap.set(value, { title: label, courseNumber, term, year })
      })
      return newMap
    })
  }, [])

  useEffect(() => {
    rememberWebsites(options)
  }, [options, rememberWebsites])

  // The options cover only the pages of search results loaded so far, so look
  // up the other courses in the list by url_path to show their details on the
  // chips. Each is requested once. A failed lookup only leaves chips without
  // details, so it isn't surfaced. (No cleanup cancels a lookup: this effect
  // re-runs as options load, and the results are still wanted then.)
  const requestedUrlPaths = useRef(new Set<string>())
  useEffect(() => {
    const loaded = new Set(options.map((option) => option.value))
    const missing = value
      .map((item) => item.id)
      .filter((id) => !loaded.has(id) && !requestedUrlPaths.current.has(id))
    if (missing.length === 0) {
      return
    }
    missing.forEach((id) => requestedUrlPaths.current.add(id))
    fetchWebsiteOptionsByUrlPath(missing)
      .then(rememberWebsites)
      .catch(() => undefined)
  }, [value, options, rememberWebsites])

  const isOptionDisabled = useCallback(
    (option: Option) => {
      return value.some((v) => v.id === option.value)
    },
    [value],
  )

  const displayValue = useMemo(
    () =>
      value.map((item) => {
        const info = websiteMap.get(item.id)
        return {
          ...item,
          subtitle: courseDetailsText(
            info?.courseNumber,
            info?.term,
            info?.year,
          ),
        }
      }),
    [value, websiteMap],
  )

  return (
    <SortableSelect
      name={name}
      value={displayValue}
      onChange={onChangeShim}
      options={options}
      defaultOptions={options}
      loadOptions={loadOptions}
      isOptionDisabled={isOptionDisabled}
      formatOptionLabel={renderCourseOptionLabel}
      getOptionLabel={courseOptionText}
      // gives the options stable class names, which forms.scss uses
      classNamePrefix="course-picker"
    />
  )
}
