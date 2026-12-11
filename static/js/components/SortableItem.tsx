import React, { useCallback } from "react"
import { useSortable } from "@dnd-kit/sortable"
import { CSS } from "@dnd-kit/utilities"

interface Props<T> {
  item: T
  id: string
  deleteItem: (item: T) => void
  title: string
  // optional secondary text shown after the title (e.g. a course's number,
  // term and year)
  subtitle?: string
}

export default function SortableItem<T>(props: Props<T>): JSX.Element {
  const { item, deleteItem, id, title, subtitle } = props

  const { attributes, listeners, setNodeRef, transform, transition } =
    useSortable({
      id,
    })

  const style = {
    transform: CSS.Transform.toString(transform),
    transition,
  }

  const deleteItemCB = useCallback(() => {
    deleteItem(item)
  }, [deleteItem, item])

  return (
    <div
      className="d-flex my-3"
      ref={setNodeRef}
      // @ts-expect-error unfortunately unavoidable because of library types :/
      style={style}
      {...attributes}
      {...listeners}
    >
      <span className="material-icons">drag_indicator</span>
      <div className="title">
        {title}
        {subtitle ? (
          <>
            {/* the margin only separates them visually; without this the
                accessible name runs the two together ("TitleSubtitle") */}
            <span className="sr-only">, </span>
            <span className="course-option-subtitle ml-2">{subtitle}</span>
          </>
        ) : null}
      </div>
      <span
        className="material-icons ml-auto gray-button hover"
        onClick={deleteItemCB}
      >
        remove_circle_outline
      </span>
    </div>
  )
}
