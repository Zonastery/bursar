# Diagram sources

Open any `.excalidraw` file in [Excalidraw](https://excalidraw.com/) or a local Excalidraw installation to edit the diagram. Export the entire canvas as a PNG at 1× scale, with a white background and 20 px padding, to the matching filename in `docs/static/img/diagrams/`.

`definitions.json` also contains semantic definitions for regeneration using the Excalidraw connector: use `create_diagram` with the relevant definition, `style: clean` and `direction: DOWN`. For subscriptions, use `create_mermaid_diagram` with its Mermaid definition and clean style. Inspect the output and update both the native source and PNG after changes.
