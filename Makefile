.PHONY: all assets storyboard render draft assert clean workflow-start workflow-feedback workflow-status smoke-review

all:
	python3 stopmotion_pipeline.py all

assets:
	python3 stopmotion_pipeline.py assets

storyboard:
	python3 stopmotion_pipeline.py storyboard --ticket local

render:
	python3 stopmotion_pipeline.py render

draft:
	python3 stopmotion_pipeline.py draft

assert:
	python3 stopmotion_pipeline.py assert

clean:
	python3 stopmotion_pipeline.py clean

workflow-start:
	python3 stopmotion_pipeline.py workflow-start --ticket VID-DEMO --force

workflow-feedback:
	python3 stopmotion_pipeline.py workflow-feedback --ticket VID-DEMO --comment "Approved storyboard; proceed to rough cut."

workflow-status:
	python3 stopmotion_pipeline.py workflow-status --ticket VID-DEMO

smoke-review:
	python3 stopmotion_pipeline.py smoke-review
