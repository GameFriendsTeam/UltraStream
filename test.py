def check_encoder():
	from util.encoder import get_available_encoders
	encoders = get_available_encoders()
	for e in encoders:
		print(e)
	if len(encoders) < 1:
		print("No encoders available")
	print("-"*10)
	from util.decode import get_available_decoders
	decoders = get_available_decoders()
	for d in decoders:
		print(d)
	if len(decoders) < 1:
		print("No decoders available")

		print("\r", end="", flush=True)

if __name__ == '__main__':
	check_encoder()