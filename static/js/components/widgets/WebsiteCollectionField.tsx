import React, { useCallback, useEffect, useState } from "react"

import SortableSelect, { SortableItem } from "./SortableSelect"
import { Option } from "./SelectField"
import { useWebsiteSelectOptions, WebsiteOption } from "../../hooks/websites"

interface Props {
  name: string
  onChange: (event: any) => void
  value: SortableItem[]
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

  const [websiteMap, setWebsiteMap] = useState<Map<string, string>>(
    new Map(value.map((item) => [item.id, item.title])),
  )

  /**
   * A little shim where we make a fake event 🤫
   */
  const onChangeShim = useCallback(
    (value: string[]) => {
      const updatedEvent = {
        target: {
          name: name.replace(/\.content$/, ""),
          value: value.map((id) => ({
            id,
            title: websiteMap.get(id) ?? id,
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
      options.forEach(({ value, label }) => {
        newMap.set(value, label)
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

  return (
    <SortableSelect
      name={name}
      value={value}
      onChange={onChangeShim}
      options={options}
      defaultOptions={options}
      loadOptions={loadOptions}
      isOptionDisabled={isOptionDisabled}
      formatOptionLabel={renderCourseOptionLabel}
    />
  )
}
