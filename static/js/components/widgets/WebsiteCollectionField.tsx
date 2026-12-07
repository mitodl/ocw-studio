import React, { useCallback, useEffect, useMemo, useState } from "react"

import SortableSelect, { SortableItem } from "./SortableSelect"
import { Option } from "./SelectField"
import { useWebsiteSelectOptions, WebsiteOption } from "../../hooks/websites"

interface Props {
  name: string
  onChange: (event: any) => void
  value: SortableItem[]
}

interface WebsiteInfo {
  title: string
  term?: string | null
  year?: string | null
}

/**
 * Build the "term year" display string (e.g. "Fall 2020") used to tell apart
 * courses that share a title. Returns an empty string when term/year are
 * unavailable.
 */
export function termYearText(
  term?: string | null,
  year?: string | null,
): string {
  return [term, year].filter(Boolean).join(" ")
}

/**
 * Render a course option in the dropdown menu: the title, with its term + year
 * underneath in a smaller, muted font (no brackets).
 *
 * react-select uses this for both the menu and the selected value, so we key
 * off `context` and render the plain title once an option is selected.
 */
export function renderCourseOptionLabel(
  option: Option,
  meta: { context: "menu" | "value" },
): React.ReactNode {
  const { label, term, year } = option as WebsiteOption
  const subtitle = termYearText(term, year)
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
   * Note we persist the *clean* course title (not the term/year display text)
   * so the saved content isn't polluted with display-only text.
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

  useEffect(() => {
    setWebsiteMap((cur) => {
      const newMap = new Map(cur)
      options.forEach(({ value, label, term, year }) => {
        newMap.set(value, { title: label, term, year })
      })
      return newMap
    })
  }, [options, setWebsiteMap])

  const isOptionDisabled = useCallback(
    (option: Option) => {
      return value.some((v) => v.id === option.value)
    },
    [value],
  )

  // Show term + year alongside the title on the selected chips. This is
  // display-only: the saved value keeps the clean title (via onChangeShim), and
  // the term/year are looked up live from the loaded options rather than stored.
  const displayValue = useMemo(
    () =>
      value.map((item) => {
        const info = websiteMap.get(item.id)
        return {
          ...item,
          subtitle: termYearText(info?.term, info?.year),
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
    />
  )
}
