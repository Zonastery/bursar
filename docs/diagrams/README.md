# Diagram sources

The published diagrams are responsive HTML in `docs/src/components/Diagram.tsx`, styled by `Diagram.module.css` with the active Docusaurus theme. Node text, kinds, and edge labels come from `definitions.json`. The component defines their layout. Update both when changing a diagram, and review light and dark themes at desktop and mobile widths.

The `.excalidraw` files are editable source illustrations. Open them in [Excalidraw](https://excalidraw.com/) or a local Excalidraw installation. The PNGs in `docs/static/img/diagrams/` are legacy exports retained for existing links and are not used in the published pages. If updating an export, use the entire canvas at 1× scale, with a white background and 20 px padding.

To regenerate using the Excalidraw connector, use `create_diagram` with the relevant definition from `definitions.json`, `style: clean` and `direction: DOWN`. For subscriptions, use `create_mermaid_diagram` with its Mermaid definition and clean style. Keep the editable source and definition in sync.
