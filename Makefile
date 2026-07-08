.PHONY: all assets render assert clean

all:
	python3 stopmotion_pipeline.py all

assets:
	python3 stopmotion_pipeline.py assets

render:
	python3 stopmotion_pipeline.py render

assert:
	python3 stopmotion_pipeline.py assert

clean:
	python3 stopmotion_pipeline.py clean
